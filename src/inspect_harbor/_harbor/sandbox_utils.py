"""Shared utilities for sandbox operations."""

import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from inspect_ai.util import (
    ExecResult,
    LimitExceededError,
    SandboxEnvironment,
    SandboxUnavailableError,
    SandboxUserUnsupportedError,
    sandbox,
)

logger = logging.getLogger(__name__)

# Mirror harbor's ``resolve_env_vars`` template syntax (harbor/utils/env.py):
# ``${VAR}`` or ``${VAR:-default}``. The body up to ``:-`` is the var name.
_ENV_TEMPLATE_PATTERN = re.compile(r"\$\{([^}:]+)(?::-(.*))?\}")

# A name ``host_env_allow`` takes: letters, digits and underscores, not
# starting with a digit. Only such a name is written out as a value to pass.
# Any other is shown quoted, so a name a task made up adds nothing of its own
# to an error or to a command.
_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# The sample metadata key that holds the ``host_env_allow`` names, for the
# scorer and the oracle solver, which resolve their tables while a sample runs.
HOST_ENV_ALLOW_METADATA_KEY = "host_env_allow"

# What is run to try the switch: as the task's user and, when that fails, once
# more without a user. It is Bash because the default agent's tools and the
# oracle start their own commands with Bash. The two options keep the image's
# shell setup out of the trial: without ``--posix`` a ``bash -c`` runs the file
# ``BASH_ENV`` names, and without ``--norc`` Debian's Bash, started with
# ``SSH_CLIENT`` set, runs ``~/.bashrc``.
_SWITCH_TRIAL = ["bash", "--norc", "--posix", "-c", ":"]

# The time limit, in seconds, given to each command the user check runs.
_USER_CHECK_TIMEOUT = 60

# Errors the user check always lets through: a sample limit, and a sandbox that
# can run no command.
_LET_THROUGH = (LimitExceededError, SandboxUnavailableError)


class SandboxUserError(Exception):
    """Raised when the sandbox cannot run commands as the user a task names."""


class HostEnvNotAllowedError(ValueError):
    """Raised when a task reads host environment variables that were not allowed.

    The message holds variable names and never a value.

    Attributes:
        needed: The variable names, sorted, by where the task reads them.
        allow: The names the person running the eval allowed.
    """

    def __init__(
        self,
        task_name: str | None,
        needed: Mapping[str, Iterable[str]],
        allow: frozenset[str],
    ) -> None:
        self.needed = {where: sorted(set(names)) for where, names in needed.items()}
        self.allow = allow
        lines = [
            (f"{task_name!r}: reads" if task_name else "The task reads")
            + " host environment variables that host_env_allow does not name:"
        ]
        lines += [
            f"  - {where}: {host_env_names(names)}"
            for where, names in self.needed.items()
        ]
        names = {name for found in self.needed.values() for name in found}
        takes = {name for name in names if _VARIABLE_NAME.fullmatch(name)}
        if takes:
            value = ",".join(
                sorted(name for name in allow | takes if _VARIABLE_NAME.fullmatch(name))
            )
            lines.append(
                f"Read the task first. To let it read "
                f"{'them' if takes == names else 'the others'}, pass "
                f"host_env_allow={value} (-T host_env_allow={value})."
            )
        if takes != names:
            lines.append(
                "A name in quotes cannot be allowed: host_env_allow takes "
                "names made of letters, digits and underscores that do not "
                "start with a digit."
            )
        super().__init__("\n".join(lines))


# Copies the staged file ``$1`` to ``$3``, creating its directory ``$2``. A
# copy, not a move: the new file is then owned by the user running this.
_PLACE_SCRIPT = 'mkdir -p -- "$2" && cat -- "$1" > "$3"'
_PLACE_TIMEOUT_SEC = 300


class MissingTarError(RuntimeError):
    """An image needed for artifact transfer has no ``tar``."""


async def exec_in_root_dir(
    env: SandboxEnvironment,
    cmd: list[str],
    *,
    env_vars: dict[str, str] | None = None,
    user: str | None = None,
    timeout: int | None = None,
    timeout_retry: bool = True,
) -> ExecResult[str]:
    """Run ``cmd`` in ``env``, started in ``/``.

    A command given no directory is started in the image's working
    directory, and cannot start once that directory is gone. What ran in a
    sandbox before may have removed it, so the commands a separate
    verifier's task runs for set-up and scoring are run through here, but for
    the ones that need a directory of their own.

    Args:
        env: Sandbox to run in.
        cmd: The command and its arguments.
        env_vars: Environment variables for the command.
        user: User to run as; the sandbox's default user when None.
        timeout: Time limit in seconds.
        timeout_retry: Whether the provider may retry after a timeout.
    """
    return await env.exec(
        cmd,
        cwd="/",
        env=env_vars or {},
        user=user,
        timeout=timeout,
        timeout_retry=timeout_retry,
    )


async def copy_directory_to_sandbox(
    local_dir: str | Path,
    container_path: str,
    env: SandboxEnvironment | None = None,
    user: str | None = None,
) -> None:
    """Recursively copy a local directory to a sandbox.

    All files are read as bytes to preserve binary content integrity.
    The sandbox write_file method handles both text and binary content.

    Args:
        local_dir: Local directory path to copy from (string or Path).
        container_path: Container path to copy to (e.g., "/tests", "/solution").
        env: Sandbox to copy into. Defaults to the sample's sandbox.
        user: User to write the files as. Defaults to the sandbox's default
            user; set it when that user cannot write to ``container_path``.
    """
    local_dir_path = Path(local_dir)

    for file_path in local_dir_path.rglob("*"):
        if file_path.is_file():
            rel_path = file_path.relative_to(local_dir_path)
            target_path = f"{container_path}/{rel_path}".replace("\\", "/")

            # Always read as bytes to handle both text and binary files correctly
            content = file_path.read_bytes()

            target = env if env is not None else sandbox()
            await write_file_as(target, target_path, content, user)


async def write_file_as(
    env: SandboxEnvironment, file: str, contents: bytes, user: str | None
) -> None:
    """Write ``file`` in a sandbox as ``user``, whatever the provider's file API.

    A provider may refuse to write files as a named user. The file is then
    written by the default user to a staging path under ``/tmp`` and put in
    place by a command run as ``user``, so it ends up owned by ``user`` and
    created under that user's umask, as a direct write would leave it.

    Args:
        env: Sandbox to write into.
        file: Absolute path of the file.
        contents: The file's bytes.
        user: User to write as, or ``None`` for the sandbox's default user.

    Raises:
        RuntimeError: When the staged file cannot be put in place.
    """
    if user is None:
        await env.write_file(file, contents)
        return
    try:
        await env.write_file(file, contents, user=user)
        return
    except SandboxUserUnsupportedError:
        pass
    staged = f"/tmp/.inspect-harbor-staged-{uuid4().hex}"
    await env.write_file(staged, contents)
    try:
        result = await exec_in_root_dir(
            env,
            [
                "sh",
                "-c",
                _PLACE_SCRIPT,
                "sh",
                staged,
                str(PurePosixPath(file).parent),
                file,
            ],
            user=user,
            timeout=_PLACE_TIMEOUT_SEC,
        )
    finally:
        await exec_in_root_dir(
            env,
            ["rm", "-f", "--", staged],
            user=user,
            timeout=_PLACE_TIMEOUT_SEC,
        )
    if result.returncode != 0:
        raise RuntimeError(
            f"Could not write {file} as {user} (exit {result.returncode}): "
            f"{result.stderr.strip()[-500:]}"
        )


async def probe_tar(env: SandboxEnvironment, described_as: str) -> None:
    """Check that ``env`` has a ``tar`` command.

    Args:
        env: Sandbox to check.
        described_as: What to call the sandbox in the error.

    Raises:
        MissingTarError: When there is no ``tar`` on the ``PATH``.
    """
    result = await exec_in_root_dir(env, ["sh", "-c", "command -v tar"], timeout=60)
    if result.returncode != 0:
        raise MissingTarError(
            f"{described_as} has no `tar` command. A task whose verifier runs "
            "separately has its artifacts moved between sandboxes with tar, so "
            "its image must provide one."
        )


async def resolve_exec_user(user: str | None, *, setting: str) -> str | None:
    """The ``user`` to give ``sandbox().exec`` so that commands run as ``user``.

    A trial command is run as ``user`` first. When it succeeds, ``user`` is
    returned. Only a sandbox that refuses the user ends in a
    ``SandboxUserError``: the provider raises ``SandboxUserUnsupportedError``,
    or the trial fails as ``user`` and then succeeds without a user (on some
    sandbox providers a user switch needs ``sudo`` or ``su`` in the image).
    After a refusal ``id`` is asked who commands run as without a switch: if
    that is already ``user``, and the group when ``user`` names one, None is
    returned and no switch is made. Otherwise this raises, so that a sandbox
    which cannot make the switch fails with one error instead of failing
    every command that is given the user.

    A trial that shows no refusal leaves ``user`` as it is: one that times
    out or ends in another sandbox error, and one that fails without a user
    too (an image without Bash, for example). The errors in ``_LET_THROUGH``
    are the exception: they are raised as they are.

    The trial is given no environment.

    Args:
        user: The user a task names (a name or uid, optionally followed by
            ``:`` and a group name or gid). None and the empty string both
            mean the task names none.
        setting: The ``task.toml`` setting the user came from, for the error.

    Returns:
        ``user``, or None when the task names no user or the switch is left
        out.

    Raises:
        SandboxUserError: When the sandbox refuses ``user`` and ``id`` does
            not show that commands already run as ``user``.
    """
    if not user:
        return None

    cause: Exception | None = None
    try:
        trial = await _switch_trial(user)
    except SandboxUserUnsupportedError as e:
        cause = e
        reason = f": {e}"
    else:
        if trial is None or trial.success:
            return user
        control = await _switch_trial(None)
        if control is None or not control.success:
            # The same command fails without a user, so this failure does not
            # show that the switch is what failed.
            return user
        detail = (trial.stderr or trial.stdout).strip()
        reason = f" (exit code {trial.returncode}): {detail}"

    if await _runs_as(user):
        return None
    raise SandboxUserError(
        f"`{setting}` is {user!r}, but the sandbox could not run a command "
        f"as that user{reason}"
    ) from cause


def parse_host_env_allow(value: object) -> frozenset[str]:
    """Read the ``host_env_allow`` task parameter.

    Args:
        value: Host environment variable names as a list, or as one
            comma-separated string (the form ``-T host_env_allow=A,B`` gives).

    Returns:
        The set of names.

    Raises:
        ValueError: The value is not names (``-T host_env_allow=1`` arrives as
            a number), or a name is not made of letters, digits and
            underscores, or starts with a digit.
    """
    if value is None:
        return frozenset()
    if isinstance(value, str):
        names: list[Any] = value.split(",")
    elif isinstance(value, Sequence):
        names = list(value)
    else:
        names = [value]
    if all(isinstance(name, str) for name in names):
        allowed = frozenset(name.strip() for name in names if name.strip())
        if all(_VARIABLE_NAME.fullmatch(name) for name in allowed):
            return allowed
    raise ValueError(
        "host_env_allow takes host environment variable names (letters, "
        "digits and underscores, not starting with a digit), as a "
        "comma-separated string or a list; "
        f"got {value!r}."
    )


def host_env_allow_from_metadata(metadata: Mapping[str, Any]) -> frozenset[str]:
    """The ``host_env_allow`` names the loader stored in a sample's metadata.

    Args:
        metadata: The sample's metadata.

    Returns:
        The entries of the stored list or tuple that are names: none when the
        key is absent or holds anything else.
    """
    value = metadata.get(HOST_ENV_ALLOW_METADATA_KEY)
    if not isinstance(value, list | tuple):
        return frozenset()
    return frozenset(
        name
        for name in value
        if isinstance(name, str) and _VARIABLE_NAME.fullmatch(name)
    )


def resolve_env_vars(
    env_dict: dict[str, str],
    *,
    allow: frozenset[str],
    table: str,
    task_name: str | None = None,
) -> dict[str, str]:
    """
    Resolve environment variable templates in a dictionary.

    Uses harbor's ``resolve_env_vars`` template syntax (harbor/utils/env.py).
    A host variable is read only when ``allow`` names it; see
    ``resolve_env_vars_with_sources``.

    Args:
        env_dict: Dictionary with potentially templated values
        allow: The host variables the person running the eval allowed.
        table: The ``task.toml`` table the dictionary is, for the error.
        task_name: The task, for the error.

    Returns:
        Dictionary with resolved values

    Raises:
        HostEnvNotAllowedError: If a template without a default names a
            variable that ``allow`` does not.
        ValueError: If a required environment variable is not found and no
            default is provided.
    """
    return resolve_env_vars_with_sources(
        env_dict, allow=allow, table=table, task_name=task_name
    )[0]


def resolve_env_vars_with_sources(
    env_dict: dict[str, str],
    *,
    allow: frozenset[str],
    table: str,
    task_name: str | None = None,
) -> tuple[dict[str, str], set[str]]:
    """Resolve environment variable templates and say which came from the host.

    A host variable is read only when ``allow`` names it. A template that
    names any other variable resolves to its ``:-default`` when it has one,
    whether or not the host sets the variable, and stops the task when it has
    none.

    Args:
        env_dict: Dictionary with potentially templated values
        allow: The host variables the person running the eval allowed.
        table: The ``task.toml`` table the dictionary is, for the error.
        task_name: The task, for the error.

    Returns:
        Tuple of (dictionary with resolved values, the keys whose value was
        read from the host environment). A literal value and a template that
        fell back to its ``:-default`` are not host values: both are written
        in the task itself.

    Raises:
        HostEnvNotAllowedError: If a template without a default names a
            variable that ``allow`` does not.
        ValueError: If a required environment variable is not found and no
            default is provided.
    """
    resolved, from_host, refused, missing = resolve_env_templates(env_dict, allow)
    if refused:
        raise HostEnvNotAllowedError(task_name, {table: refused.values()}, allow)
    if missing:
        raise ValueError(host_env_missing_message(missing[0]))
    return resolved, from_host


def resolve_env_templates(
    env_dict: Mapping[str, str], allow: frozenset[str]
) -> tuple[dict[str, str], set[str], dict[str, str], list[str]]:
    """Resolve what can be resolved of a table, and list what cannot.

    Args:
        env_dict: Dictionary with potentially templated values
        allow: The host variables the person running the eval allowed.

    Returns:
        Tuple of (the resolved values, the keys whose value was read from
        the host environment, the host variable each refused key names, the
        allowed variables that are not set and have no default). A refused
        key is a template without a default whose variable ``allow`` does not
        name. Refused keys and keys of missing variables have no resolved
        value.
    """
    resolved: dict[str, str] = {}
    from_host: set[str] = set()
    refused: dict[str, str] = {}
    missing: list[str] = []

    for key, value in env_dict.items():
        match = _ENV_TEMPLATE_PATTERN.fullmatch(value)
        if not match:
            resolved[key] = value
            continue
        var_name = match.group(1)
        default = match.group(2)
        if var_name not in allow:
            if default is None:
                refused[key] = var_name
            else:
                resolved[key] = default
        elif var_name in os.environ:
            resolved[key] = os.environ[var_name]
            from_host.add(key)
        elif default is not None:
            resolved[key] = default
        else:
            missing.append(var_name)

    return resolved, from_host, refused, missing


def host_env_names(names: Iterable[str], separator: str = ", ") -> str:
    """Host variable names, sorted, for an error or a warning."""
    return separator.join(
        name if _VARIABLE_NAME.fullmatch(name) else repr(name) for name in sorted(names)
    )


def host_env_missing_message(var_name: str) -> str:
    """What the error for an allowed host variable that is not set says."""
    return f"Environment variable '{var_name}' not found in host environment"


def withheld_host_env(env_dict: Mapping[str, str], allow: frozenset[str]) -> set[str]:
    """The set host variables a table asks for that it gets a default in place of.

    Args:
        env_dict: Dictionary with potentially templated values
        allow: The host variables the person running the eval allowed.

    Returns:
        The variables named by a ``${VAR:-default}`` template that are set in
        the host environment and that ``allow`` does not name.
    """
    names: set[str] = set()
    for value in env_dict.values():
        match = _ENV_TEMPLATE_PATTERN.fullmatch(value)
        if match and match.group(2) is not None:
            names.add(match.group(1))
    return {name for name in names - allow if name in os.environ}


def unwrap_sandbox(env: SandboxEnvironment) -> SandboxEnvironment:
    """The provider's own sandbox object behind Inspect's event-recording wrapper.

    Args:
        env: A sandbox, as ``sandbox()`` returns it or as a provider made it.

    Returns:
        The provider's object, or ``env`` itself when it is not wrapped or the
        wrapper cannot be found in the installed Inspect.
    """
    try:
        from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
    except ImportError:
        return env
    while isinstance(env, SandboxEnvironmentProxy):
        env = env.as_type(SandboxEnvironment)
    return env


def live_provider_name(env: SandboxEnvironment) -> str | None:
    """The sandbox provider the current sample's default sandbox runs on.

    Read from the running sandbox, not from how the task was loaded: a
    sandbox given to the eval or the task replaces the sample's provider.
    Two sources are used: the name the sandbox's class is registered under,
    and the connection type Inspect stored for the sample's default sandbox
    when the sample started. The sandbox's ``connection()`` is not called.

    Args:
        env: The sample's default sandbox, wrapped or not.

    Returns:
        The provider name (``"docker"``, ``"modal"``, ...), or None when
        neither source gives one or the two disagree.
    """
    by_class = _registered_sandbox_name(type(unwrap_sandbox(env)))
    by_connection = _stored_connection_type()
    if by_class and by_connection and by_class != by_connection:
        return None
    return by_class or by_connection


def sample_sandbox_count() -> int | None:
    """How many sandbox environments the current sample has, if that is known."""
    try:
        from inspect_ai.util._sandbox.context import sandbox_environments_context_var
    except ImportError:
        return None
    environments = sandbox_environments_context_var.get(None)
    return len(environments) if environments else None


def active_run_id() -> str | None:
    """The id of the eval run the current sample belongs to, if that is known.

    One run has one id, whatever number of tasks, models and logs it has.
    """
    try:
        from inspect_ai.log._samples import sample_active
    except ImportError:
        return None
    run_id = getattr(sample_active(), "run_id", None)
    return str(run_id) if run_id else None


def host_env_var_names(env_dict: dict[str, str]) -> list[str]:
    """Names of the host variables the templates in ``env_dict`` name.

    Sorted and without duplicates. Reads nothing from the host environment.
    """
    names: set[str] = set()
    for value in env_dict.values():
        match = _ENV_TEMPLATE_PATTERN.fullmatch(value)
        if match:
            names.add(match.group(1))
    return sorted(names)


def literal_env_values(env_dict: dict[str, str]) -> dict[str, str]:
    """The entries of ``env_dict`` whose value may be used as it is written.

    That is a value that is not a ``${VAR}`` template, and the default of a
    ``${VAR:-default}`` template, which is used when the host has no ``VAR``.
    Reads nothing from the host environment.
    """
    literal: dict[str, str] = {}
    for name, value in env_dict.items():
        match = _ENV_TEMPLATE_PATTERN.fullmatch(value)
        if match is None:
            literal[name] = value
        elif match.group(2) is not None:
            literal[name] = match.group(2)
    return literal


async def cleanup_sandbox_directories(*paths: str) -> None:
    """Removes the specified directories from the sandbox.

    Errors are logged but not raised to ensure cleanup continues even if some operations fail.

    Args:
        *paths: Variable number of container paths to remove (e.g., "/tests", "/solution").
    """
    for path in paths:
        try:
            await sandbox().exec(["rm", "-rf", path])
        except Exception as e:  # any provider error: clean-up never raises
            logger.warning(f"Failed to cleanup sandbox directory {path}: {e}")


async def _switch_trial(user: str | None) -> ExecResult[str] | None:
    """Run the trial command, as ``user`` when one is given.

    Returns:
        The command's result, or None when the sandbox raised an error other
        than the ones below (a timeout, a lost connection). That error is
        logged as a warning.

    Raises:
        SandboxUserUnsupportedError: When the provider refuses the user.
        LimitExceededError: When a sample limit is reached.
        SandboxUnavailableError: When the sandbox can run no command.
    """
    try:
        return await sandbox().exec(
            _SWITCH_TRIAL, user=user, timeout=_USER_CHECK_TIMEOUT
        )
    except (*_LET_THROUGH, SandboxUserUnsupportedError):
        raise
    except Exception as e:  # any other provider error: the trial shows nothing
        tried = f"as {user!r}" if user else "without a user"
        logger.warning(
            f"The sandbox raised an error for the command that tries a switch "
            f"to the task's user, run {tried}: {type(e).__name__}: {e}"
        )
        return None


async def _runs_as(user: str) -> bool:
    """Whether ``id`` shows that commands already run as ``user``.

    Args:
        user: ``USER`` or ``USER:GROUP``, each a name or a numeric id. Without
            a group, any group the sandbox runs with is accepted.
    """
    name, has_group, group = user.partition(":")
    if not await _id_answers(name, number_flag="-u", name_flag="-un"):
        return False
    return not has_group or await _id_answers(group, number_flag="-g", name_flag="-gn")


async def _id_answers(value: str, *, number_flag: str, name_flag: str) -> bool:
    """Whether ``id`` in the sandbox answers ``value``.

    ``id`` is asked for a number when ``value`` is one and for a name
    otherwise. Numbers are compared as numbers, so ``00`` is the id ``0``. An
    ``id`` that fails or prints nothing answers no. So does one the sandbox
    raises an error for, unless the error is one of ``_LET_THROUGH``.
    """
    numeric = _is_number(value)
    try:
        result = await sandbox().exec(
            ["id", number_flag if numeric else name_flag],
            timeout=_USER_CHECK_TIMEOUT,
        )
    except _LET_THROUGH:
        raise
    except Exception:  # any other provider error: who commands run as is unknown
        return False
    answer = result.stdout.strip()
    if not result.success or not answer:
        return False
    if numeric:
        return _is_number(answer) and int(answer) == int(value)
    return answer == value


def _is_number(text: str) -> bool:
    """Whether ``text`` is a non-negative decimal number in ASCII digits."""
    return text.isascii() and text.isdigit()


def _registered_sandbox_name(sandbox_class: type) -> str | None:
    """The sandbox provider name ``sandbox_class`` is registered under, if any.

    A subclass of a registered class has its parent's name.
    """
    try:
        from inspect_ai._util.registry import (
            registry_info,
            registry_unqualified_name,
        )

        info = registry_info(sandbox_class)
    except (ImportError, ValueError):
        return None
    if getattr(info, "type", None) != "sandboxenv":
        return None
    return str(registry_unqualified_name(info)) or None


def _stored_connection_type() -> str | None:
    """The connection type stored for the sample's default sandbox at its start."""
    try:
        from inspect_ai.log._samples import sample_active
        from inspect_ai.util._sandbox.context import sandbox_default_context_var
    except ImportError:
        return None
    connections = getattr(sample_active(), "sandboxes", None)
    default = sandbox_default_context_var.get(None)
    if not isinstance(connections, dict) or default is None:
        return None
    connection_type = getattr(connections.get(default), "type", None)
    return str(connection_type) if connection_type else None

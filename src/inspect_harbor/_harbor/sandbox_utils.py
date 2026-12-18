"""Shared utilities for sandbox operations."""

import logging
import os
import re
from pathlib import Path

from inspect_ai.util import SandboxEnvironment, sandbox

logger = logging.getLogger(__name__)

# Mirror harbor's ``resolve_env_vars`` template syntax (harbor/utils/env.py):
# ``${VAR}`` or ``${VAR:-default}``. The body up to ``:-`` is the var name.
_ENV_TEMPLATE_PATTERN = re.compile(r"\$\{([^}:]+)(?::-(.*))?\}")


async def copy_directory_to_sandbox(local_dir: str | Path, container_path: str) -> None:
    """Recursively copy a local directory to the sandbox.

    All files are read as bytes to preserve binary content integrity.
    The sandbox write_file method handles both text and binary content.

    Args:
        local_dir: Local directory path to copy from (string or Path).
        container_path: Container path to copy to (e.g., "/tests", "/solution").
    """
    local_dir_path = Path(local_dir)

    for file_path in local_dir_path.rglob("*"):
        if file_path.is_file():
            rel_path = file_path.relative_to(local_dir_path)
            target_path = f"{container_path}/{rel_path}".replace("\\", "/")

            # Always read as bytes to handle both text and binary files correctly
            content = file_path.read_bytes()

            await sandbox().write_file(target_path, content)


def resolve_env_vars(env_dict: dict[str, str]) -> dict[str, str]:
    """
    Resolve environment variable templates in a dictionary.

    Matches harbor's own ``resolve_env_vars`` (harbor/utils/env.py)
    so the agent/verifier/solution environments resolve identically
    to a native harbor run.

    Args:
        env_dict: Dictionary with potentially templated values

    Returns:
        Dictionary with resolved values

    Raises:
        ValueError: If a required environment variable is not found and no
            default is provided.
    """
    return resolve_env_vars_with_sources(env_dict)[0]


def resolve_env_vars_with_sources(
    env_dict: dict[str, str],
) -> tuple[dict[str, str], set[str]]:
    """Resolve environment variable templates and say which came from the host.

    Args:
        env_dict: Dictionary with potentially templated values

    Returns:
        Tuple of (dictionary with resolved values, the keys whose value was
        read from the host environment). A literal value and a template that
        fell back to its ``:-default`` are not host values: both are written
        in the task itself.

    Raises:
        ValueError: If a required environment variable is not found and no
            default is provided.
    """
    resolved: dict[str, str] = {}
    from_host: set[str] = set()

    for key, value in env_dict.items():
        match = _ENV_TEMPLATE_PATTERN.fullmatch(value)
        if match:
            var_name = match.group(1)
            default = match.group(2)
            if var_name in os.environ:
                resolved[key] = os.environ[var_name]
                from_host.add(key)
            elif default is not None:
                resolved[key] = default
            else:
                raise ValueError(
                    f"Environment variable '{var_name}' not found in host environment"
                )
        else:
            resolved[key] = value

    return resolved, from_host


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


def host_env_var_names(env_dict: dict[str, str]) -> list[str]:
    """Names of the host variables ``resolve_env_vars`` would read for ``env_dict``.

    Sorted and without duplicates. Reads nothing from the host environment.
    """
    names: set[str] = set()
    for value in env_dict.values():
        match = _ENV_TEMPLATE_PATTERN.fullmatch(value)
        if match:
            names.add(match.group(1))
    return sorted(names)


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

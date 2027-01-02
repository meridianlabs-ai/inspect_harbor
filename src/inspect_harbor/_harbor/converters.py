"""Converters for Harbor tasks to Inspect AI structures."""

import functools
import logging
import math
import os
import re
import stat
from collections.abc import Callable, Collection
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml
from inspect_ai.dataset import Sample
from inspect_ai.util import (
    ComposeBuild,
    ComposeConfig,
    ComposeService,
    SandboxEnvironmentSpec,
)
from inspect_ai.util._sandbox.compose import (
    ComposeDeploy,
    ComposeDeviceReservation,
    ComposeHealthcheck,
    ComposeResourceConfig,
    ComposeResourceReservations,
    ComposeVolumeMount,
)

from inspect_harbor._harbor.compose_policy import (
    Refusal,
    allows_everything,
    build_keeps_directory,
    build_keeps_name,
    build_path_on_this_host,
    clean_docker_host_path,
    compose_refusals,
    enforce_compose_policy,
    image_tag_refusal,
    is_docker_host_path,
    is_drive_path,
    short_form_fields,
)
from inspect_harbor._harbor.models import (
    MAIN_SERVICE_NAME,
    EnvironmentConfig,
    HealthcheckConfig,
    NetworkMode,
)
from inspect_harbor._harbor.paths import (
    EnvironmentPaths,
    environment_content_hash,
    sanitize_docker_image_name,
)
from inspect_harbor._harbor.sandbox_utils import (
    HOST_ENV_ALLOW_METADATA_KEY,
    HostEnvNotAllowedError,
    host_env_missing_message,
    resolve_env_templates,
    withheld_host_env,
)
from inspect_harbor._harbor.setup import ENVIRONMENT_SERVICES_METADATA_KEY
from inspect_harbor._harbor.task_dir import HarborTask

logger = logging.getLogger(__name__)

# Named compose volumes that stand in for Harbor's per-trial host log
# directories. A task's docker-compose.yaml mounts them as
# ``${HOST_VERIFIER_LOGS_PATH}:${ENV_VERIFIER_LOGS_PATH}`` and so on; Harbor
# points ``HOST_*`` at directories in the trial's output folder on the Docker
# host. We have no host side (the sandbox may not even be local Docker), so
# ``HOST_*`` expands to a project-scoped named volume instead: still shared
# between the services of one sample, never shared between samples, and torn
# down with the project.
_LOG_VOLUMES: dict[str, str] = {
    "VERIFIER_LOGS": "harbor-verifier-logs",
    "AGENT_LOGS": "harbor-agent-logs",
    "ARTIFACTS": "harbor-artifacts",
}

# Short-form mount options that Compose reads as options of a bind: the
# SELinux label and the propagation mode.
_BIND_MOUNT_OPTIONS = frozenset(
    {"z", "Z", "shared", "slave", "private", "rshared", "rslave", "rprivate"}
)

# What an error about such a directory says (see ``_refuse_rewritten_directory``).
_ANOTHER_BUILD_PATH = (
    "Docker's build could read this directory's path as another path, because of a "
    "'%{', a '${' or characters it may rewrite; rename the directory"
)

# Where a task reads host environment variables, as an error names the place.
_ENV_TABLE = "`[environment].env`"
_VERIFIER_TABLE = "`[verifier].env`"
_COMPOSE_FILE = "docker-compose.yaml"

# Stands in for a value read from the host environment while the converted
# file is searched for the references Compose would still fill in. A host
# value is not searched: a reference in it is not one the task wrote. An empty
# host value is written as it is, since it puts nothing between the texts
# either side of it.
_HOST_VALUE = "\x00"

# A variable reference as Compose finds one in a string value: ``$NAME`` or
# ``${NAME`` followed by anything. ``$$`` is its escape for a literal ``$``.
# Compose matches a name without regard to case, which takes in the two
# letters that fold to an ASCII one there: the long s and the Kelvin sign.
# The name is empty when a host value follows the ``$`` directly.
_NAME_START = "A-Za-z_\u017f\u212a"
_COMPOSE_REFERENCE = re.compile(
    rf"\$\$|\$\{{?([{_NAME_START}][{_NAME_START}0-9]*|(?={_HOST_VALUE}))"
)

# What an error shows in place of a host value.
_HOST_VALUE_SHOWN = "<host value>"

# The lines of an env file that ``_env_file_names`` goes on to search for
# host variables: blank or a comment, or from the first column a name alone
# or ``NAME=value`` whose value is unquoted or is one quoted text with nothing
# after it. Compose starts a new statement after a closing quote on the same
# line and reads escapes inside double quotes, so these do not match: a quote
# in an unquoted value, a backslash inside quotes, and a backslash in an
# unquoted value that holds a ``$``.
_ENV_FILE_NAME = "[A-Za-z_][A-Za-z0-9_]*"
_ENV_FILE_LINE = re.compile(
    r"[ \t]*(?P<comment>#.*)?"
    rf"|(?P<alone>{_ENV_FILE_NAME})[ \t]*"
    rf"|{_ENV_FILE_NAME}="
    r"""(?:[^"'\\]*|[^"'$]*|"[^"\\]*"[ \t]*|'[^'\\]*'[ \t]*)"""
)


def harbor_to_compose_config(
    harbor_task: HarborTask,
    override_cpus: int | None = None,
    override_memory_mb: int | None = None,
    override_gpus: int | None = None,
    compose_allow: frozenset[str] = frozenset(),
    host_env_allow: frozenset[str] = frozenset(),
    host_env_withheld: set[str] | None = None,
    *,
    image_tag: Callable[[], str] | None = None,
    escape_host_values: bool = True,
    escape_task_values: bool = True,
) -> ComposeConfig:
    """Convert Harbor task environment to Inspect ComposeConfig.

    A host environment variable is read for ``[environment].env`` and for
    the compose file only when ``host_env_allow`` names it. For any other
    variable these stop the task: a ``[environment].env`` template without a
    default, a reference that would be left for Compose to fill in from the
    host, in the compose file or in an ``[environment].env`` value, and an
    ``environment`` or ``build.args`` entry without a value that Compose
    would take from the host. With the ``host-binds`` grant the env files the
    compose file names are held to ``host_env_allow`` as well (see
    ``_env_file_reads``).

    Args:
        harbor_task: The Harbor task to convert.
        override_cpus: Override the number of CPUs for the default service.
        override_memory_mb: Override the memory (in MB) for the default service.
        override_gpus: Override the number of GPUs for the default service.
        compose_allow: Grants for what the task's compose file may ask of the
            machine (see ``compose_policy``).
        host_env_allow: The host environment variables the task may read.
        host_env_withheld: When given, gains each variable that is set in the
            host environment, is not in ``host_env_allow``, and whose
            reference became its default.
        image_tag: Returns the tag for the image built from ``environment/``.
            Called only when a service needs the tag. Defaults to the
            content-hash tag of ``environment/``, derived at most once.
        escape_host_values: Write each ``$`` in a value read from the host
            environment as ``$$``, which Docker Compose reads as one ``$``.
            Compose then hands the value on as the host holds it and fills in
            nothing inside it. For a sandbox provider that reads the config
            without Compose, pass ``False``.
        escape_task_values: Write each ``$`` in ``[environment].docker_image``,
            the ``[environment].healthcheck`` command and ``gpu_types`` as
            ``$$``, so that Compose fills in nothing inside them. Pass
            ``False`` only for a sandbox provider that never hands the config
            to Compose.

    Returns:
        ComposeConfig: The compose configuration for the task.

    Raises:
        HostEnvNotAllowedError: The task reads a host environment variable
            that ``host_env_allow`` does not name.
        ValueError: The task's compose file asks for access that
            ``compose_allow`` does not grant, the path of the environment
            directory holds a ``$``, Docker's build would read the path of a
            directory it builds from as another one, or an env file cannot
            be checked for the variables it reads.
    """
    env_dir = harbor_task.paths.environment_dir
    _refuse_dollar_in_path(harbor_task.name, Path(env_dir))
    compose_yaml_path = env_dir / "docker-compose.yaml"
    env_config = harbor_task.config.environment

    cpus, memory_mb, gpus = effective_resources(
        env_config, override_cpus, override_memory_mb, override_gpus
    )
    gpu_deploy = _create_gpu_deploy_config(
        gpus, env_config.gpu_types, escape=escape_task_values
    )

    # The image tag hashes every file in the environment directory, so derive
    # it only when a service needs it, and then once. The task env touches the
    # host environment; resolve it once too.
    main_image = image_tag or functools.cache(
        functools.partial(_image_name, harbor_task)
    )
    task_env, blanked_env, refused = _task_env(
        harbor_task.name,
        env_config.env,
        host_env_allow,
        escape_host_values=escape_host_values,
    )
    if host_env_withheld is not None:
        host_env_withheld |= withheld_host_env(env_config.env, host_env_allow)
    # Compose fills in the references left in a value it is given, from the
    # host environment, so what the task wrote in a value counts as read.
    host_reads: dict[str, set[str]] = {
        _ENV_TABLE: {*refused, *_compose_reads(blanked_env)} - host_env_allow
    }

    if compose_yaml_path.exists():
        with open(compose_yaml_path, encoding="utf-8") as f:
            raw_yaml = f.read()
        # Parse first and substitute inside each string value, as Compose
        # does, so a substituted value stays the text it was: ``3.10`` stays
        # ``"3.10"`` rather than becoming the number 3.1, and a value holding
        # ``: `` or `` #`` cannot change the file's structure.
        parsed = yaml.safe_load(raw_yaml)
        # Kept as the file wrote it, for a refusal to quote.
        written: dict[str, Any] = parsed if isinstance(parsed, dict) else {}

        def expand(env: dict[str, str], *, blank_host: bool) -> Callable[[str], str]:
            return lambda value: _expand_compose_vars(
                value,
                harbor_task,
                cpus,
                memory_mb,
                main_image,
                env,
                allow=host_env_allow,
                blank_host=blank_host,
                withheld=host_env_withheld,
                escape_host_values=escape_host_values,
            )

        compose_dict = _expand_in_tree(parsed, expand(task_env, blank_host=False))
        # Only an allowed variable puts a host value in the file, so without
        # one the file as expanded is the file to search.
        blanked = (
            _expand_in_tree(parsed, expand(blanked_env, blank_host=True))
            if host_env_allow
            else compose_dict
        )
        host_reads[_COMPOSE_FILE] = (
            _compose_reads(blanked) | _passed_through(blanked, task_env)
        ) - host_env_allow
        if "host-binds" in compose_allow:
            # Without the grant the compose policy stops a task that names an
            # env file, so no file of the task's choosing is opened for one.
            try:
                env_file_reads = _env_file_reads(
                    harbor_task.name, compose_dict, Path(env_dir)
                )
            except ValueError:
                # A path that holds a variable the task may not read cannot
                # be followed. The error that names the variable comes first.
                _refuse_host_reads(harbor_task.name, host_reads, host_env_allow)
                raise
            for where, names in env_file_reads:
                host_reads[where] = names - host_env_allow
        _refuse_host_reads(harbor_task.name, host_reads, host_env_allow)
        _stringify_environment_values(compose_dict, harbor_task.name)
        refusals = compose_refusals(
            compose_dict or {},
            Path(env_dir),
            _LOG_VOLUMES.values(),
            written,
            no_network=_is_no_network(env_config),
        )
        if any(refusal.grant is None for refusal in refusals):
            # Inspect's compose model would stop on these keys next, with an
            # error that does not name the task.
            enforce_compose_policy(harbor_task.name, refusals, compose_allow)
        compose_config = ComposeConfig(**compose_dict)
    else:
        _refuse_host_reads(harbor_task.name, host_reads, host_env_allow)
        compose_dict = None
        written = {}
        refusals: list[Refusal] = []
        # Dockerfile-only (or prebuilt-image) task: Harbor's base overlay is
        # the whole compose project, so start from an empty ``main`` and let
        # ``_complete_main_service`` fill it in like any other. With no
        # sibling services to reach, a networked ``main`` joins Docker's
        # default bridge; left unset, compose would create a network per
        # sample, and Docker's address pools hold only a few dozen of those.
        compose_config = ComposeConfig(
            services={
                MAIN_SERVICE_NAME: ComposeService(
                    network_mode=None if _is_no_network(env_config) else "bridge"
                )
            }
        )

    default_name, default_service = _find_default_service(compose_config, harbor_task)
    if default_name == MAIN_SERVICE_NAME:
        # Only the agent's service stands on Harbor's base overlay. In a
        # compose file written for Inspect, where ``default`` or an
        # ``x-default`` service is the agent's, a service called ``main`` is
        # an ordinary sidecar and stays as written.
        _complete_main_service(
            default_service, harbor_task, escape_task_values=escape_task_values
        )
    _anchor_build_contexts(compose_config, Path(env_dir))
    if compose_dict:
        # A service with a build and a name of its own stores the build under
        # that name. ``main`` may have gained its build just above.
        # With the grant every name is allowed, so the task's own name is
        # not worked out here. With every grant it is, for the warning that
        # says which grants the task used.
        names_judged = "image-tags" not in compose_allow or allows_everything(
            compose_allow
        )
        for svc_name, svc in compose_config.services.items():
            if svc.build is not None and svc.image and names_judged:
                refusal = image_tag_refusal(
                    svc_name, svc.image, _own_image(main_image), compose_dict, written
                )
                if refusal:
                    refusals.append(refusal)
    # Two steps replace what the task wrote: a GPU count replaces the
    # ``deploy`` of the agent's service, and a log volume shared with ``main``
    # replaces a mount ``main`` had at the same path. The policy is enforced
    # after these two, so that it judges what is handed on, and before the
    # steps below: a task that is refused stops here.
    judged = {
        name: (svc.deploy, list(svc.volumes or []))
        for name, svc in compose_config.services.items()
    }
    if gpu_deploy:
        default_service.deploy = gpu_deploy
    dropped = _resolve_log_volumes(
        compose_config,
        main=default_service if default_name == MAIN_SERVICE_NAME else None,
    )
    # First, because no grant lifts it, and the policy would name one.
    _refuse_split_mounts(compose_config, Path(env_dir), harbor_task.name)
    enforce_compose_policy(
        harbor_task.name, _handed_on(refusals, judged, compose_config), compose_allow
    )
    if default_name != "default":
        # Inspect's Docker provider only recognises a service named
        # ``default`` or one flagged ``x-default``; Harbor's is ``main``.
        default_service.x_default = True
    # Harbor injects ``[environment].env`` into ``main`` because that is
    # always its agent service; ours is whichever service the agent
    # runs in, so the env follows the same rule.
    if task_env:
        default_service.environment = {
            **_environment_dict(default_service.environment),
            **task_env,
        }
    if cpus is not None:
        default_service.cpus = cpus
    if memory_mb is not None:
        default_service.mem_limit = f"{memory_mb}m"
    if env_config.healthcheck is not None:
        if default_service.healthcheck is None:
            default_service.healthcheck = _harbor_healthcheck_to_compose(
                env_config.healthcheck, escape=escape_task_values
            )
        else:
            # A compose service can only carry one healthcheck, and the
            # one the task ships is the more specific declaration.
            logger.warning(
                "%r declares both `[environment].healthcheck` in task.toml "
                "and a healthcheck on the default service of its "
                "docker-compose.yaml; keeping the compose healthcheck and "
                "ignoring the task.toml one.",
                harbor_task.name,
            )

    # Network isolation applies to every service that does not declare
    # its own networking. Harbor also leaves task-authored
    # ``network_mode``/``networks`` alone, but it puts the remaining
    # services into one shared egress-sidecar network namespace, where
    # they still reach each other over localhost; ``network_mode:
    # none`` isolates them from each other as well (documented in
    # docs/datasets.qmd). An empty ``network_mode`` or ``networks`` is not
    # networking of the service's own, and neither is a ``network_mode``
    # the converter could not resolve: Compose connects such a service to
    # the project's default network when the project has one.
    if _is_no_network(env_config):
        for service in compose_config.services.values():
            if service.networks or _declares_network_mode(service.network_mode):
                continue
            service.network_mode = "none"

    # Pin a stable `image:` tag so builds are reused across runs. When
    # ``main`` is the agent's service it gets the name ``${MAIN_IMAGE_NAME}``
    # expands to; any other service that builds adds ``__<service>``, and
    # that includes a sidecar called ``main``.
    for svc_name, svc in compose_config.services.items():
        if svc.build is not None and not svc.image:
            svc.image = (
                main_image()
                if svc is default_service and svc_name == MAIN_SERVICE_NAME
                else sanitize_docker_image_name(f"{main_image()}__{svc_name}")
            )

    for service_name, source, volume in dropped:
        logger.warning(
            "%r: dropping mount %r on service %r; it mounts a subpath of a "
            "Harbor host log directory, which inspect_harbor maps to the "
            "named volume %r. Subpath mounts are not translated.",
            harbor_task.name,
            source,
            service_name,
            volume,
        )
    # After the log mounts are volumes: what is left with a relative source
    # is a path in the task.
    _anchor_bind_sources(compose_config, Path(env_dir))

    return compose_config


def harbor_task_to_sample(
    harbor_task: HarborTask,
    sandbox_env_name: str = "docker",
    override_cpus: int | None = None,
    override_memory_mb: int | None = None,
    override_gpus: int | None = None,
    compose_allow: frozenset[str] = frozenset(),
    sample_id: str | None = None,
    host_env_allow: frozenset[str] = frozenset(),
    host_env_withheld: set[str] | None = None,
) -> Sample:
    """Convert a Harbor task to an Inspect AI Sample.

    ``host_env_allow`` is stored in the sample's metadata, as names, for the
    scorer and the oracle solver: they resolve ``[verifier].env`` and
    ``[solution].env`` while the sample runs. A ``[verifier].env`` template
    the scorer would refuse stops the task here, before anything runs.

    Args:
        harbor_task: The Harbor task to convert.
        sandbox_env_name: Sandbox environment name (default: ``docker``).
        override_cpus: Override the number of CPUs for the environment.
        override_memory_mb: Override the memory (in MB) for the environment.
        override_gpus: Override the number of GPUs for the environment.
        compose_allow: Grants for what the task's compose file may ask of the
            machine (see ``compose_policy``).
        sample_id: Override the resulting ``Sample.id``. Defaults to
            ``harbor_task.name`` when ``None``. Used by the loader to
            disambiguate samples whose Harbor names collide.
        host_env_allow: The host environment variables the task may read.
        host_env_withheld: When given, gains each variable that is set in the
            host environment, is not in ``host_env_allow``, and that the task
            asks for with a ``:-default``, which it gets instead.

    Returns:
        Sample: Inspect AI sample with sandbox configuration.

    Raises:
        HostEnvNotAllowedError: The task reads a host environment variable
            that ``host_env_allow`` does not name.
    """
    # The agent's service and a verifier that runs the agent's image share
    # one tag, so the environment directory is hashed at most once for both.
    environment_image_tag = functools.cache(functools.partial(_image_name, harbor_task))
    verifier_env = harbor_task.config.verifier.env
    solution_env = harbor_task.config.solution.env
    host_reads: dict[str, set[str]] = {}
    compose_config: ComposeConfig | None = None
    try:
        compose_config = harbor_to_compose_config(
            harbor_task,
            override_cpus=override_cpus,
            override_memory_mb=override_memory_mb,
            override_gpus=override_gpus,
            compose_allow=compose_allow,
            host_env_allow=host_env_allow,
            host_env_withheld=host_env_withheld,
            image_tag=environment_image_tag,
            # Inspect's Docker provider runs the config through Compose with
            # the host environment. For any other provider a host value is
            # written as the host holds it (maintainer decision, 2026-12-30).
            escape_host_values=sandbox_env_name == "docker",
            # Inspect's Kubernetes provider reads the config without Compose.
            escape_task_values=sandbox_env_name != "k8s",
        )
    except HostEnvNotAllowedError as e:
        # Joined with the verifier's below, so one error names them all.
        host_reads = {where: set(names) for where, names in e.needed.items()}
    # Imported here because verifier_plan builds its compose config with this
    # module's helpers.
    from inspect_harbor._harbor.verifier_plan import (
        VERIFIER_ENVIRONMENT_ENV_TABLE,
        VERIFIER_PLAN_METADATA_KEY,
        resolve_verifier_plan,
    )

    verifier_plan = resolve_verifier_plan(
        harbor_task,
        override_cpus=override_cpus,
        override_memory_mb=override_memory_mb,
        override_gpus=override_gpus,
        environment_image_tag=environment_image_tag,
    )
    # A separate verifier's container has an ``env`` table of its own when
    # the task gives it an environment; otherwise it is ``[environment].env``,
    # which is held to ``host_env_allow`` above.
    verifier_container_env = (
        verifier_plan.container_env_raw
        if verifier_plan is not None
        and harbor_task.config.verifier.environment is not None
        else {}
    )
    host_reads[_VERIFIER_TABLE] = set(
        resolve_env_templates(verifier_env, host_env_allow)[2].values()
    )
    host_reads[VERIFIER_ENVIRONMENT_ENV_TABLE] = set(
        resolve_env_templates(verifier_container_env, host_env_allow)[2].values()
    )
    _refuse_host_reads(harbor_task.name, host_reads, host_env_allow)
    assert compose_config is not None
    if host_env_withheld is not None:
        host_env_withheld |= withheld_host_env(verifier_env, host_env_allow)
        host_env_withheld |= withheld_host_env(verifier_container_env, host_env_allow)
        host_env_withheld |= withheld_host_env(solution_env, host_env_allow)

    metadata: dict[str, Any] = {
        "task_name": harbor_task.name,
        "task_dir": str(harbor_task.task_dir),
        "test_path": str(harbor_task.paths.test_path),
        "tests_dir": str(harbor_task.paths.tests_dir),
        "solution_dir": str(harbor_task.paths.solution_dir),
        "solve_path": str(harbor_task.paths.solve_path),
        "verifier_timeout_sec": harbor_task.config.verifier.timeout_sec,
        "verifier_env": verifier_env,
        "solution_env": solution_env,
        HOST_ENV_ALLOW_METADATA_KEY: sorted(host_env_allow),
        "verifier_user": _user_to_str(harbor_task.config.verifier.user),
        "agent_user": _user_to_str(harbor_task.config.agent.user),
        "harbor_config": harbor_task.config.model_dump(),
    }

    # Recorded for the setup-time check that every service has a sandbox.
    # Left out for a single service to keep the metadata small.
    if len(compose_config.services) > 1:
        # The agent's service first: the one flagged ``x-default``, or
        # else the one called ``default``.
        services = compose_config.services
        agent = next((n for n, svc in services.items() if svc.x_default), "default")
        metadata[ENVIRONMENT_SERVICES_METADATA_KEY] = sorted(
            services, key=lambda name: name != agent
        )

    if harbor_task.config.task is not None:
        package_info = harbor_task.config.task
        metadata["package_name"] = package_info.name
        metadata["package_description"] = package_info.description
        metadata["package_keywords"] = list(package_info.keywords)
        metadata["package_authors"] = [a.model_dump() for a in package_info.authors]

    if verifier_plan is not None:
        metadata[VERIFIER_PLAN_METADATA_KEY] = verifier_plan.model_dump(mode="json")

    return Sample(
        input=harbor_task.instruction,
        id=sample_id if sample_id is not None else harbor_task.name,
        sandbox=SandboxEnvironmentSpec(sandbox_env_name, compose_config),
        metadata=metadata,
    )


def environment_compose_config(
    env_dir: Path,
    env_config: EnvironmentConfig,
    image_tag: Callable[[], str],
    *,
    override_cpus: int | None = None,
    override_memory_mb: int | None = None,
    override_gpus: int | None = None,
    network: Literal["none", "project", "bridge"],
    resolve_env: bool = True,
    host_env_allow: frozenset[str] = frozenset(),
    task_name: str | None = None,
    escape_host_values: bool = True,
    escape_task_values: bool = True,
) -> ComposeConfig:
    """Build a single-service compose config for an environment directory.

    The service runs ``env_config.docker_image`` when set, else the image
    built from ``env_dir/Dockerfile`` and tagged ``image_tag()``. A
    ``docker-compose.yaml`` in ``env_dir`` is not read here.

    Args:
        env_dir: Directory holding the Dockerfile (the build context).
        env_config: The environment section the service is configured from.
        image_tag: Returns the tag for the built image. Called only when no
            ``docker_image`` is set, so a prebuilt image costs no tag (a
            content-hash tag reads every file of the build directory).
        override_cpus: Override the number of CPUs.
        override_memory_mb: Override the memory (in MB).
        override_gpus: Override the number of GPUs.
        network: ``"none"`` for no network, ``"bridge"`` for Docker's default
            bridge, ``"project"`` for the compose project's own network.
        resolve_env: Resolve ``${VAR}`` references in ``env_config.env`` from
            the host and set them on the service. When ``False`` the service
            gets no environment, so host values stay out of the result.
        host_env_allow: The host environment variables ``env_config.env`` may
            read, as for ``harbor_to_compose_config``.
        task_name: The task, for an error about ``env_config.env``.
        escape_host_values: As for ``harbor_to_compose_config``.
        escape_task_values: As for ``harbor_to_compose_config``.

    Returns:
        ComposeConfig: A config with one ``default`` service.

    Raises:
        HostEnvNotAllowedError: ``resolve_env`` is set and ``env_config.env``
            reads a host environment variable that ``host_env_allow`` does
            not name.
        ValueError: The path of ``env_dir`` holds a ``$``.
    """
    _refuse_dollar_in_path(task_name, env_dir)
    cpus, memory_mb, gpus = effective_resources(
        env_config, override_cpus, override_memory_mb, override_gpus
    )
    # Resolve ``${VAR}`` / ``${VAR:-default}`` references.
    resolved_env: dict[str, str | None] | None = None
    if env_config.env and resolve_env:
        values, blanked, refused = _task_env(
            task_name,
            env_config.env,
            host_env_allow,
            escape_host_values=escape_host_values,
        )
        # Compose fills in the references left in a value it is given.
        _refuse_host_reads(
            task_name,
            {_ENV_TABLE: {*refused, *_compose_reads(blanked)} - host_env_allow},
            host_env_allow,
        )
        resolved_env = dict(values)
    builds = (env_dir / "Dockerfile").exists() and not env_config.docker_image
    service = ComposeService(
        # Use prebuilt image if specified, otherwise tag our build output
        # with a deterministic name derived from its content.
        image=(
            (
                _compose_literal(env_config.docker_image)
                if escape_task_values
                else env_config.docker_image
            )
            if env_config.docker_image
            else image_tag()
        ),
        # Use Dockerfile if it exists and no prebuilt image specified
        build=ComposeBuild(context=str(env_dir)) if builds else None,
        cpus=cpus,
        mem_limit=f"{memory_mb}m" if memory_mb is not None else None,
        command="tail -f /dev/null",
        init=True,
        network_mode={"none": "none", "bridge": "bridge", "project": None}[network],
        deploy=_create_gpu_deploy_config(
            gpus, env_config.gpu_types, escape=escape_task_values
        ),
        environment=resolved_env,
        healthcheck=(
            _harbor_healthcheck_to_compose(
                env_config.healthcheck, escape=escape_task_values
            )
            if env_config.healthcheck is not None
            else None
        ),
    )

    return ComposeConfig(services={"default": service})


def effective_resources(
    env_config: EnvironmentConfig,
    override_cpus: int | None = None,
    override_memory_mb: int | None = None,
    override_gpus: int | None = None,
) -> tuple[float | None, int | None, int | None]:
    """CPUs, memory (MB) and GPUs for an environment, after overrides.

    An override wins as given. Memory declared by the task is raised to a
    6 GiB floor; undeclared values stay ``None``.
    """
    if override_cpus is not None:
        cpus: float | None = float(override_cpus)
    elif env_config.cpus is not None:
        cpus = float(env_config.cpus)
    else:
        cpus = None

    MIN_MEMORY_MB = 6144  # 6 GB
    if override_memory_mb is not None:
        memory_mb: int | None = override_memory_mb
    elif env_config.memory_mb is not None:
        memory_mb = max(env_config.memory_mb, MIN_MEMORY_MB)
    else:
        memory_mb = None

    gpus = override_gpus if override_gpus is not None else env_config.gpus
    return cpus, memory_mb, gpus


def image_tag(
    build_dir: Path, docker_image: str | None = None, service: str | None = None
) -> str:
    """The ``hb__<content hash>`` tag for the image built from ``build_dir``.

    The hash is ``environment_content_hash`` of the directory, which says
    what it covers.
    Extra compose services that build their own image get a ``__<service>``
    suffix.
    """
    digest = environment_content_hash(build_dir, docker_image=docker_image)
    suffix = f"__{service}" if service else ""
    return sanitize_docker_image_name(f"hb__{digest}{suffix}")


def _image_name(harbor_task: HarborTask, service: str | None = None) -> str:
    """The ``hb__<environment hash>`` name for a task's built image.

    It has the form of the name Harbor exports to compose files as
    ``MAIN_IMAGE_NAME``.
    """
    return image_tag(
        Path(harbor_task.paths.environment_dir),
        harbor_task.config.environment.docker_image,
        service,
    )


def _refuse_dollar_in_path(task_name: str | None, directory: Path) -> None:
    """Stop when the path of an environment directory holds a ``$``.

    The path is written into the compose config after the config was searched
    for references, and Compose reads a ``$`` as the start of a substitution,
    so Docker could be given another path or a host value. It is not escaped
    as ``$$``: a sandbox provider that does not run Compose would take both
    characters as they are.

    Raises:
        ValueError: The path holds a ``$``.
    """
    if "$" in str(directory):
        raise ValueError(
            (f"{task_name!r}: the" if task_name else "The")
            + f" path of a task's directory must not contain '$': {str(directory)!r}"
        )


def _refuse_rewritten_directory(build_dir: Path) -> None:
    """Stop when Docker's build may read a directory of a task as another one.

    The whole path is judged. Its names above the task may be the choice of
    the task's author too: a local dataset can hold a link to a task.

    Raises:
        ValueError: The path, or the real path, may be read as another one.
    """
    if not build_keeps_directory(build_dir):
        real = os.path.realpath(build_dir)
        shown = real if build_keeps_name(build_dir) else str(build_dir)
        raise ValueError(f"{_ANOTHER_BUILD_PATH}: {shown!r}")


def _own_image(main_image: Callable[[], str]) -> str | None:
    """The task's own image name, or ``None`` when it cannot be derived.

    The name hashes every file in the environment directory. A file that
    cannot be read stops that, and a compose file that got this far did not
    use ``${MAIN_IMAGE_NAME}``, so none of its names is the task's own.
    """
    try:
        return main_image()
    except OSError:
        return None


def _handed_on(
    refusals: list[Refusal],
    judged: dict[str, tuple[ComposeDeploy | None, list[str | ComposeVolumeMount]]],
    config: ComposeConfig,
) -> list[Refusal]:
    """The refusals whose value the converted config still holds.

    The policy reads the file as the task wrote it, and two converter steps
    replace part of that: a GPU count from ``task.toml`` or the runner
    replaces the ``deploy`` of the agent's service, and a log volume shared
    with ``main`` replaces a mount ``main`` had at the same path. A value
    that was replaced is not handed to the sandbox and needs no grant.

    Args:
        refusals: What the policy found.
        judged: Each service's ``deploy`` and mounts as the policy saw them.
        config: The config after those two steps.

    Returns:
        The refusals that still stand.
    """
    kept: list[Refusal] = []
    for refusal in refusals:
        before = judged.get(refusal.service or "")
        service = config.services.get(refusal.service or "")
        if before is not None and service is not None:
            deploy, mounts = before
            if refusal.key == "deploy" and service.deploy is not deploy:
                continue
            if (
                refusal.key == "volumes"
                and refusal.index is not None
                and mounts[refusal.index] not in (service.volumes or [])
            ):
                continue
        kept.append(refusal)
    return kept


def _resolve_task_env(
    harbor_task: HarborTask, allow: frozenset[str], *, escape_host_values: bool
) -> dict[str, str]:
    """``[environment].env`` with its ``${VAR}`` templates resolved.

    Harbor resolves these when the environment starts, so an unset host
    variable fails that trial. We resolve at task construction, which fails the
    dataset load instead; that is deliberate (a missing key is a setup error
    better caught before an eval is launched), but the error has to say which
    task and which variable.

    Raises:
        HostEnvNotAllowedError: A template without a default names a host
            variable that ``allow`` does not.
        ValueError: An allowed variable is not set and has no default.
    """
    values, _, refused = _task_env(
        harbor_task.name,
        harbor_task.config.environment.env,
        allow,
        escape_host_values=escape_host_values,
    )
    if refused:
        raise HostEnvNotAllowedError(harbor_task.name, {_ENV_TABLE: refused}, allow)
    return values


def _task_env(
    task_name: str | None,
    env: dict[str, str],
    allow: frozenset[str],
    *,
    escape_host_values: bool,
) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """An environment table's ``env`` resolved, and what of it cannot be.

    With ``escape_host_values``, a value read from the host is written for
    Compose (see ``_compose_literal``).

    Returns:
        Tuple of (the resolved values, the same with ``_HOST_VALUE`` in place
        of each value read from the host that is not empty, the host variables that templates
        without a default name and ``allow`` does not). When the last is not
        empty the task is not going to load, and the first is the second:
        a key without a value has ``_HOST_VALUE`` there too.

    Raises:
        ValueError: An allowed variable is not set and has no default, and
            no variable is refused.
    """
    resolved, from_host, refused, missing = resolve_env_templates(env, allow)
    if missing and not refused:
        raise ValueError(
            (f"{task_name!r}: cannot" if task_name else "Cannot")
            + f" resolve `[environment].env`: {host_env_missing_message(missing[0])}"
        )
    blanked = {
        key: resolved[key]
        if key in resolved and not (key in from_host and resolved[key])
        else _HOST_VALUE
        for key in env
    }
    if refused:
        return blanked, blanked, sorted(set(refused.values()))
    if escape_host_values:
        resolved = {
            key: _compose_literal(value) if key in from_host else value
            for key, value in resolved.items()
        }
    return resolved, blanked, []


def _refuse_host_reads(
    task_name: str | None, host_reads: dict[str, set[str]], allow: frozenset[str]
) -> None:
    """Stop a task that reads a host variable ``allow`` does not name.

    Args:
        task_name: The task, for the error.
        host_reads: The variables read that ``allow`` does not name, by
            where the task reads them. A place may have none.
        allow: The variables the person running the eval allowed.

    Raises:
        HostEnvNotAllowedError: Some place has a variable.
    """
    needed = {where: names for where, names in host_reads.items() if names}
    if needed:
        raise HostEnvNotAllowedError(task_name, needed, allow)


def _compose_reads(node: Any) -> set[str]:
    """The variables Compose would fill in from the host in a converted file.

    Compose substitutes in every string value, whatever form the reference
    has (``$NAME``, ``${NAME}``, ``${NAME-default}``, ``${NAME:?error}``, and
    so on), and reads the text of a default for further references. It does
    not substitute in mapping keys. They are searched all the same: the
    compose model can turn a mapping into the text of a value, and its keys
    are then part of what Compose reads.

    Args:
        node: A parsed compose file after ``_expand_compose_vars``, or any
            part of one.

    Returns:
        The name of every reference left in a string value or key. A reference
        whose name runs into ``_HOST_VALUE`` is returned as its text with
        ``_HOST_VALUE_SHOWN`` after it, which is not a name that can be
        allowed: the variable Compose would read depends on the host value.
    """
    names: set[str] = set()
    seen: set[int] = set()

    def walk(item: Any) -> None:
        if isinstance(item, str):
            for match in _COMPOSE_REFERENCE.finditer(item):
                if match.group(1) is None:  # the ``$$`` escape
                    continue
                if item.startswith(_HOST_VALUE, match.end()):
                    names.add(match.group(0) + _HOST_VALUE_SHOWN)
                else:
                    names.add(match.group(1))
        elif isinstance(item, dict | list) and id(item) not in seen:
            seen.add(id(item))
            if isinstance(item, dict):
                for key in item:
                    if isinstance(key, str):
                        walk(key)
            for value in item.values() if isinstance(item, dict) else item:
                walk(value)

    walk(node)
    return names


def _passed_through(compose: Any, task_env: Collection[str] = ()) -> set[str]:
    """The variables a compose file takes from the host by naming them alone.

    A service's ``environment`` entry without a value (``- NAME`` in a list,
    ``NAME:`` with nothing after it in a mapping) is given the host's value
    by Compose, and so is such an entry under ``build.args``. Compose
    substitutes in a list entry before it looks for the ``=``, so an entry
    whose name is not settled yet is returned too, as its text, which is not
    a name that can be allowed: one with a ``$`` before any ``=`` (a
    reference can take in the ``=`` or leave a name behind), and one without
    an ``=`` that holds ``_HOST_VALUE``.

    The ``environment`` of the agent's service is given ``[environment].env``
    over what the file wrote, so an entry there that the table sets takes
    nothing from the host, unless its name holds ``_HOST_VALUE``: that entry
    is named by a host value, not by the table. The agent's service is the
    first one flagged ``x-default: true``, or else ``default``, or else
    ``main`` (see ``_find_default_service``). When a flag is written as
    anything but ``true`` or ``false``, the agent's service is not worked out
    here, and no entry is left out.

    Args:
        compose: A parsed compose file after ``_expand_compose_vars``.
        task_env: The names ``[environment].env`` sets.

    Returns:
        The names of those entries.
    """
    names: set[str] = set()
    found = compose.get("services") if isinstance(compose, dict) else None
    services: dict[Any, Any] = found if isinstance(found, dict) else {}
    flags = {
        name: service.get("x-default")
        for name, service in services.items()
        if isinstance(service, dict)
    }
    settled = all(flag is None or isinstance(flag, bool) for flag in flags.values())
    agent = next(
        (
            name
            for name in (
                *(name for name, flag in flags.items() if flag is True),
                "default",
                MAIN_SERVICE_NAME,
            )
            if name in services
        ),
        None,
    )
    for service_name, service in services.items():
        if not isinstance(service, dict):
            continue
        replaced = (
            {name for name in task_env if _HOST_VALUE not in name}
            if service_name == agent and settled
            else set[str]()
        )
        build = service.get("build")
        for block, is_environment in (
            (service.get("environment"), True),
            (build.get("args") if isinstance(build, dict) else None, False),
        ):
            entries: set[str] = set()
            if isinstance(block, dict):
                entries.update(
                    str(key) for key, value in block.items() if value is None
                )
            elif isinstance(block, list):
                for entry in block:
                    if not isinstance(entry, str):
                        continue
                    name, has_value, _ = entry.partition("=")
                    if "$" in name.replace("$$", ""):
                        entries.add(entry)
                    elif not has_value:
                        entries.add(name)
            names |= entries - replaced if is_environment else entries
    return {name.replace(_HOST_VALUE, _HOST_VALUE_SHOWN) for name in names}


def _env_file_reads(
    task_name: str | None, compose: Any, environment_dir: Path
) -> list[tuple[str, set[str]]]:
    """The variables Compose would read from the host for each ``env_file``.

    Compose reads a service's env files itself when the sandbox starts. It
    fills in the references in them from the host environment, whether or not
    a reference has a default, and gives a line that is a name alone the
    host's value. The converter hands the files on as they are, so every
    variable found here is one the host is read for.

    Args:
        task_name: The task, for the error.
        compose: A parsed compose file after ``_expand_compose_vars``.
        environment_dir: The task's ``environment/`` directory.

    Returns:
        For each service with an ``env_file``, where an error says the
        variables are read and their names.

    Raises:
        ValueError: An env file cannot be checked (see ``_env_file_names``).
    """
    reads: list[tuple[str, set[str]]] = []
    found = compose.get("services") if isinstance(compose, dict) else None
    services: dict[Any, Any] = found if isinstance(found, dict) else {}
    for service_name, service in services.items():
        entries = service.get("env_file") if isinstance(service, dict) else None
        if not entries:
            continue
        where = f"`env_file` of service {str(service_name)!r}"
        names: set[str] = set()
        for entry in entries if isinstance(entries, list) else [entries]:
            try:
                names |= _env_file_names(entry, environment_dir)
            except ValueError as not_checked:
                raise ValueError(
                    (f"{task_name!r}: the" if task_name else "The")
                    + f" {where} cannot be checked for host environment "
                    + f"variables: {not_checked}"
                ) from None
        reads.append((where, names))
    return reads


def _env_file_names(path: Any, environment_dir: Path) -> set[str]:
    """The variables Compose would read from the host for one env file.

    Only one of the task's own files is read: a regular file under
    ``environment_dir``, named by a path that starts with that directory and
    goes down from it through no symbolic link, where that directory is not
    a symbolic link itself. Such a path names the same
    file for Compose as it does here, and what an error then names is text the
    task wrote. The file is read more strictly than Compose reads it: only
    lines that match ``_ENV_FILE_LINE``, in which every ``$`` starts ``$NAME``
    or ``${NAME`` followed by ``}`` or an operator. A reference counts in a
    quoted value too. A comment is not searched.

    Args:
        path: An ``env_file`` entry after ``_expand_compose_vars``.
        environment_dir: The task's ``environment/`` directory.

    Returns:
        The names of the references and of the lines that are a name alone.

    Raises:
        ValueError: The file is not one of the task's own, cannot be read as
            text, or has a line that is not read here. The message is the
            reason alone and holds nothing from the path or the file.
    """
    not_own = ValueError(
        "it is not a file of the task's own: a regular file under `environment/`, "
        "named from `${CONTEXT_DIR}` without a `$`, a `..` or a symbolic link"
    )
    if not isinstance(path, str) or "$" in path:
        raise not_own
    try:
        below = Path(path).relative_to(environment_dir).parts
    except ValueError:
        raise not_own from None
    if ".." in below:
        raise not_own
    try:
        step = environment_dir
        if not stat.S_ISDIR(os.lstat(step).st_mode):
            raise not_own
        for index, part in enumerate(below, start=1):
            step = step / part
            mode = os.lstat(step).st_mode
            if not (stat.S_ISREG(mode) if index == len(below) else stat.S_ISDIR(mode)):
                raise not_own
        text = step.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise ValueError("it is not a file that can be read as text") from None
    names: set[str] = set()
    for number, line in enumerate(text.replace("\r\n", "\n").split("\n"), start=1):
        form = _ENV_FILE_LINE.fullmatch(line)
        not_read = ValueError(f"line {number} is not in a form that is read for them")
        if form is None or not line.replace("\t", " ").isprintable():
            raise not_read
        if form["comment"]:
            continue
        if form["alone"]:
            names.add(form["alone"])
        for dollar in re.finditer(r"\$", line):
            reference = _COMPOSE_REFERENCE.match(line, dollar.start())
            if reference is None or not reference.group(1):
                raise not_read
            follows = line[reference.end() : reference.end() + 1]
            if reference.group(0).startswith("${") and follows not in tuple("}:-?+"):
                raise not_read
            names.add(reference.group(1))
    return names


def _user_to_str(user: str | int | None) -> str | None:
    """Coerce Harbor's ``user`` config (str | int | None) to Inspect's ``str | None``."""
    return str(user) if user is not None else None


def _complete_main_service(
    main: ComposeService, harbor_task: HarborTask, *, escape_task_values: bool = True
) -> None:
    """Fill in what Harbor's base compose overlay gives the ``main`` service.

    Harbor layers ``docker-compose-build.yaml`` (or ``-prebuilt.yaml`` when
    ``[environment].docker_image`` is set) under every task's compose file, so
    a task may declare ``main`` with only ``depends_on`` or ``environment``
    and still get an image, a build context and a keep-alive command.
    Compose merges mappings, so a task ``build:`` that omits ``context`` picks
    up the environment directory too. The task's own values always win, and
    that includes ``command: null``: written out, it clears the overlay's
    keep-alive in the merge, so the image's own command runs.

    The build overlay sets a build and no image, so a task ``image:`` on
    ``main`` does not replace the build: it names the tag the build gets
    (``image: ${MAIN_IMAGE_NAME}`` is the usual form). There are two
    exceptions, and in both the image stays one to pull: a task with no
    Dockerfile has nothing to build, and an image pinned by digest
    (``name@sha256:...``) is not a name a build can be tagged with.

    The overlay's ``pull_policy: build`` is not reproduced: Inspect's Docker
    provider runs ``compose build`` itself before ``up``, unless the run
    asks for prebuilt images (``--sandbox-prebuilt``).

    A ``main`` that declares its own ``build:`` is built even when
    ``[environment].docker_image`` is set. Harbor skips ``compose build`` in
    that case, but the merged service still carries the ``build:``, so
    ``compose up`` builds it anyway wherever the prebuilt image is not already
    present locally; building is the deterministic reading of that.

    When the keep-alive command is ours, the service also gets ``init: true``
    unless the task wrote ``init`` itself (``init: null`` included). The overlay does not set it, but the
    keep-alive runs as PID 1 and ignores SIGTERM there, so without an init
    process every sample waits out Docker's stop timeout at teardown, and
    nothing reaps the processes an agent leaves behind.
    """
    docker_image = harbor_task.config.environment.docker_image
    environment_dir = Path(harbor_task.paths.environment_dir)
    if main.build is None:
        if docker_image:
            if not main.image:
                main.image = (
                    _compose_literal(docker_image)
                    if escape_task_values
                    else docker_image
                )
        elif not main.image or (
            "@" not in main.image and (environment_dir / "Dockerfile").exists()
        ):
            main.build = ComposeBuild(context=str(environment_dir))
    elif isinstance(main.build, ComposeBuild) and not main.build.context:
        main.build.context = str(environment_dir)
    if "command" not in main.model_fields_set:
        main.command = ["sh", "-c", "sleep infinity"]
        if "init" not in main.model_fields_set:
            main.init = True


def _anchor_build_contexts(config: ComposeConfig, environment_dir: Path) -> None:
    """Resolve relative build contexts against the task's environment directory.

    Harbor runs compose with the environment directory as the project
    directory, so ``build: ./service`` or ``context: .`` in a task's compose
    file names a path inside it, and a ``build:`` without ``context`` means
    the environment directory itself. Inspect writes the generated compose
    file elsewhere and resolves a relative context against the working
    directory, so every service's context is made absolute here. A path is
    also cleaned of ``..`` as text, and so is ``build.dockerfile``, so the
    strings handed on are the ones the compose policy judged. URLs, ``git@``
    remotes, paths that start with ``~`` and paths that still hold a
    ``${VAR}`` are left as written.

    Raises:
        ValueError: A context or Dockerfile is in the environment directory, and
            Docker's build may read that directory's path as another one.
    """
    own = os.path.realpath(environment_dir)
    for service in config.services.values():
        if service.build is None:
            continue
        dockerfile: str | None = None
        if isinstance(service.build, str):
            context = _anchor_build_context(service.build, environment_dir)
            service.build = context
        else:
            context = _anchor_build_context(
                service.build.context or ".", environment_dir
            )
            service.build.context = context
            dockerfile = service.build.dockerfile
            if dockerfile and "$" not in dockerfile and not dockerfile.startswith("~"):
                # Read against the context, so cleaned but not anchored.
                service.build.dockerfile = os.path.normpath(dockerfile)
        dockerfile_dir = os.path.dirname(
            os.path.normpath(os.path.join(context, dockerfile or "Dockerfile"))
        )
        try:
            # A relative context left as written is followed from the working
            # directory, as Inspect's Docker provider reads it, a URL included.
            reads = [Path(os.path.realpath(path)) for path in (context, dockerfile_dir)]
        except (OSError, ValueError):
            continue  # Docker cannot open it either
        if any(path.is_relative_to(own) for path in reads):
            _refuse_rewritten_directory(environment_dir)


def _refuse_split_mounts(
    config: ComposeConfig, environment_dir: Path, task_name: str
) -> None:
    """Stop when Compose would split a short-form mount at a ``:`` in its path.

    Raises:
        ValueError: The environment directory's path holds a ``:`` that would
            split a short-form mount in another place. The source is left out
            of the error: it may hold values from the host.
    """
    own_path = str(environment_dir)
    own_path_splits = short_form_fields(f"{own_path}:/") != [own_path, "/"]
    for name, service in config.services.items():
        for mount in service.volumes or []:
            if not isinstance(mount, str):
                continue
            fields = _anchored_fields(mount, environment_dir)
            # ``${CONTEXT_DIR}`` is filled in by now, so a mount that used it
            # is already split at the directory's own ``:``.
            if (own_path_splits and own_path in mount) or (
                short_form_fields(":".join(fields)) != fields
            ):
                raise ValueError(
                    f"{task_name!r}: a short-form mount cannot name a path that "
                    f"holds a ':', in the `volumes` of service {name!r}"
                )


def _anchor_bind_sources(config: ComposeConfig, environment_dir: Path) -> None:
    """Resolve relative bind sources against the task's environment directory.

    A task mounts its own files with a relative source (``./setup.json``),
    which Compose reads against the directory of the compose file. Inspect
    writes the generated file elsewhere and refuses a relative source, so the
    source is made absolute here, as build contexts are. A path, absolute
    ones included, is also cleaned of ``..`` as text: the compose policy
    judged the cleaned path, and a path with a symlink before a ``..`` names
    another file when it is opened uncleaned. A short-form mount is split as
    the policy split it, so a source with a drive letter is cleaned too where
    the policy judged it as a path. A short-form source that is a volume
    name, and any source that starts with ``~`` or still holds a ``$``, is
    left as written. On a Windows host a source that starts with ``/`` is
    handed to Docker as Compose hands it on, without a drive, cleaned as the
    policy cleaned it.
    """
    for service in config.services.values():
        if not service.volumes:
            continue
        anchored: list[str | ComposeVolumeMount] = []
        for mount in service.volumes:
            if isinstance(mount, str):
                mount = ":".join(_anchored_fields(mount, environment_dir))
            elif (
                mount.type == "bind"
                and mount.source
                and "$" not in mount.source
                and not mount.source.startswith("~")
            ):
                mount.source = _anchor_bind_source(mount.source, environment_dir)
            anchored.append(mount)
        service.volumes = anchored


def _anchored_fields(mount: str, environment_dir: Path) -> list[str]:
    """The fields of a short-form mount, with a source that is a path anchored."""
    source, *rest = short_form_fields(mount)
    is_path = source.startswith((".", "/")) or is_drive_path(source)
    if rest and is_path and "$" not in source:
        source = _anchor_bind_source(source, environment_dir)
    return [source, *rest]


def _anchor_bind_source(source: str, environment_dir: Path) -> str:
    """One bind source that is a path, absolute and cleaned."""
    if is_docker_host_path(source):
        # With a backslash the policy did not clean it, and asked for every
        # grant a path can need.
        return source if "\\" in source else clean_docker_host_path(source)
    return os.path.normpath(environment_dir / source)


def _anchor_build_context(context: str, environment_dir: Path) -> str:
    """One build context, absolute and cleaned when it is a local path."""
    if "$" in context or "://" in context or context.startswith(("git@", "~")):
        return context
    return os.path.normpath(environment_dir / build_path_on_this_host(context))


def _without_bind_options(target_and_options: str) -> str:
    """Drop the bind options from the ``:TARGET[:OPTIONS]`` tail of a short-form mount.

    Compose reads the options in ``_BIND_MOUNT_OPTIONS`` into the mount's
    ``bind`` block whether the source is a path or a volume name. The others
    (``ro``, ``rw``, ``nocopy``) apply to a volume and are kept.
    """
    parts = target_and_options.split(":")
    if len(parts) != 3:
        return target_and_options
    options = [o for o in parts[2].split(",") if o not in _BIND_MOUNT_OPTIONS]
    return ":".join(parts[:2] + ([",".join(options)] if options else []))


def _environment_dict(
    environment: list[str] | dict[str, str | None] | None,
) -> dict[str, str | None]:
    """A compose ``environment`` block as a mapping, whichever form it used."""
    if environment is None:
        return {}
    if isinstance(environment, dict):
        return dict(environment)
    result: dict[str, str | None] = {}
    for entry in environment:
        key, sep, value = entry.partition("=")
        result[key] = value if sep else None
    return result


def _stringify_environment_values(compose_dict: Any, task_name: str) -> None:
    """Turn number and boolean ``environment`` values written in the file into strings.

    Compose accepts ``RETRIES: 3`` and passes the variable as a string, while
    ``ComposeConfig`` accepts only strings. Substituted values are strings
    already (see ``_expand_in_tree``); this covers values written literally.
    Each string is spelled as Compose spells the parsed value: ``true`` and
    ``false`` in lower case, integers in decimal, and floats in Go's shortest
    form (see ``_go_float_string``). Compose reads YAML 1.2 and this parser
    YAML 1.1, so some values parse differently and come out differently. For
    example ``yes``/``no``/``on``/``off`` become ``"true"``/``"false"`` and
    ``5:30`` becomes ``"330"`` where Compose keeps the text, and ``1e3`` and
    ``0o17`` stay as written where Compose gives ``"1000"`` and ``"15"``.
    Quote such a value to keep it as written. List entries are left alone:
    Compose rejects a number there too.

    Raises:
        ValueError: When an integer is outside the 64-bit range: its spelling
            is lost once parsed, and Compose keeps some such values as
            written (``0x`` followed by 40 hex digits) and turns others into
            floats, so any string made here could differ from what Compose
            passes.
    """
    if not isinstance(compose_dict, dict):
        return
    services = compose_dict.get("services")
    if not isinstance(services, dict):
        return
    for service_name, service in services.items():
        environment = service.get("environment") if isinstance(service, dict) else None
        if not isinstance(environment, dict):
            continue
        for key, value in environment.items():
            if isinstance(value, bool):
                environment[key] = "true" if value else "false"
            elif isinstance(value, int):
                if not -(2**63) <= value < 2**64:
                    raise ValueError(
                        f"{task_name!r}: docker-compose.yaml sets {key} in "
                        f"service {service_name!r} to an integer outside the "
                        "64-bit range. Quote the value to pass it as written."
                    )
                environment[key] = str(value)
            elif isinstance(value, float):
                environment[key] = _go_float_string(value)


def _go_float_string(value: float) -> str:
    """Spell a float as Go's ``strconv.FormatFloat(value, 'g', -1, 64)`` does.

    This is how Compose turns a float ``environment`` value into a string:
    the shortest digits that read back as the same float, in exponent form
    when the decimal exponent is below -4 or at least 6 (``1e+06``,
    ``1.5e-05``), plain otherwise (``1``, ``1.5``, ``0.0001``).
    """
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    sign = "-" if math.copysign(1.0, value) < 0 else ""
    if value == 0:
        return f"{sign}0"
    # ``repr`` gives the shortest digits that round-trip, as Go does.
    _, digit_tuple, exponent = Decimal(repr(abs(value))).normalize().as_tuple()
    digits = "".join(map(str, digit_tuple))
    point = len(digits) + int(exponent)  # digits before the decimal point
    exp10 = point - 1
    if exp10 < -4 or exp10 >= 6:
        mantissa = digits[0] + (f".{digits[1:]}" if len(digits) > 1 else "")
        return f"{sign}{mantissa}e{'-' if exp10 < 0 else '+'}{abs(exp10):02d}"
    if point <= 0:
        return f"{sign}0.{'0' * -point}{digits}"
    if point >= len(digits):
        return f"{sign}{digits}{'0' * (point - len(digits))}"
    return f"{sign}{digits[:point]}.{digits[point:]}"


def _resolve_log_volumes(
    config: ComposeConfig, main: ComposeService | None = None
) -> list[tuple[str, str, str]]:
    """Turn the expanded ``HOST_*`` mounts into declared named volumes.

    After ``_expand_compose_vars`` a ``HOST_*`` mount source is one of the
    names in ``_LOG_VOLUMES``. Short-form and long-form mounts of the whole
    directory are declared at the top level (a long-form ``type: bind`` becomes
    ``type: volume``), without the options that describe a bind: the SELinux
    label and the propagation mode in either form, and ``create_host_path``.
    ``${HOST_ARTIFACTS_PATH}/`` and ``${HOST_ARTIFACTS_PATH}/.``
    are the whole directory too, and are mounted under the bare volume name.
    A mount of a *subpath* of the directory
    (``${HOST_ARTIFACTS_PATH}/out``) is valid under Harbor's host binds. It is
    not translated: it is dropped rather than left to fail at ``compose up``.

    ``main``, when it is the agent's service, also gets each log volume that
    another service mounts (see ``_share_log_volumes_with_main``).

    Returns:
        The subpath mounts that were dropped, each as the service, the mount
        source and the volume it is a subpath of. The caller warns about
        them once the policy has let the task through.
    """
    dropped: list[tuple[str, str, str]] = []
    volume_names = set(_LOG_VOLUMES.values())
    referenced: set[str] = set()
    shared: set[str] = set()
    for service_name, service in config.services.items():
        kept: list[str | ComposeVolumeMount] = []
        for mount in service.volumes or []:
            if isinstance(mount, str):
                source = mount.split(":", 1)[0]
            else:
                source = mount.source or ""
            root, _, subpath = source.partition("/")
            if root not in volume_names:
                kept.append(mount)
            elif any(part not in ("", ".") for part in subpath.split("/")):
                dropped.append((service_name, source, root))
            else:
                referenced.add(root)
                if service is not main:
                    shared.add(root)
                if isinstance(mount, str):
                    mount = root + _without_bind_options(mount[len(source) :])
                else:
                    mount.source = root
                    if mount.type in (None, "bind"):
                        mount.type = "volume"
                    # ``create_host_path`` and ``propagation`` describe a
                    # bind, whatever type the mount was written with.
                    mount.bind = None
                kept.append(mount)
        if service.volumes is not None:
            service.volumes = kept
    if main is not None:
        _share_log_volumes_with_main(main, sorted(shared))
    if referenced:
        config.volumes = config.volumes or {}
        for name in sorted(referenced):
            config.volumes.setdefault(name, {})
    return dropped


def _share_log_volumes_with_main(main: ComposeService, volumes: list[str]) -> None:
    """Mount in ``main`` each log volume that another service mounts.

    Harbor mounts the trial's log directories into ``main`` for every task, in
    an override applied after the task's compose file. A sidecar that mounts
    ``${HOST_AGENT_LOGS_PATH}`` therefore shares the directory with the agent
    and the verifier whether or not ``main`` declares the mount, and a mount
    the task gave ``main`` at the same path is replaced in that merge. Only the
    volumes another service mounts are added here.
    """
    paths = EnvironmentPaths()
    targets = {
        _LOG_VOLUMES["VERIFIER_LOGS"]: paths.verifier_dir,
        _LOG_VOLUMES["AGENT_LOGS"]: paths.agent_dir,
        _LOG_VOLUMES["ARTIFACTS"]: paths.artifacts_dir,
    }
    for volume in volumes:
        target = targets[volume]
        there = [m for m in main.volumes or [] if _mount_target(m) == target]
        if any(_mount_source(m) == volume for m in there):
            continue
        kept = [m for m in main.volumes or [] if _mount_target(m) != target]
        main.volumes = [*kept, f"{volume}:{target}"]


def _mount_source(mount: str | ComposeVolumeMount) -> str | None:
    """The source of a mount; ``None`` for a single-field short-form mount.

    A short-form mount is split as Compose splits it, so a source with a
    drive letter is one field.
    """
    if isinstance(mount, str):
        fields = short_form_fields(mount)
        return fields[0] if len(fields) > 1 else None
    return mount.source


def _mount_target(mount: str | ComposeVolumeMount) -> PurePosixPath | None:
    """The container path of a mount, in either form, split as ``_mount_source`` splits."""
    if isinstance(mount, str):
        fields = short_form_fields(mount)
        target = fields[1] if len(fields) > 1 else fields[0]
    else:
        target = mount.target
    return PurePosixPath(target) if target else None


def _find_default_service(
    config: ComposeConfig, harbor_task: HarborTask
) -> tuple[str, ComposeService]:
    """Find the service the agent runs in, adding ``main`` when there is none.

    Priority: ``x-default: true`` > service named "default" or "main".
    Harbor always runs the agent in ``main``; the other rules keep compose
    files written for Inspect working.

    Harbor's base overlay defines ``main`` under every task's compose file,
    so a file that declares only sidecars still runs the agent in a ``main``
    built from the task's Dockerfile or pulled from
    ``[environment].docker_image``. Such a file gets an empty ``main`` here
    for ``_complete_main_service`` to fill in.

    Raises:
        ValueError: The file declares no agent service and the task has
            neither a Dockerfile nor ``[environment].docker_image``.
    """
    for name, svc in config.services.items():
        if svc.x_default:
            return name, svc
    for candidate in ("default", MAIN_SERVICE_NAME):
        if candidate in config.services:
            return candidate, config.services[candidate]
    environment_dir = Path(harbor_task.paths.environment_dir)
    if (
        not harbor_task.config.environment.docker_image
        and not (environment_dir / "Dockerfile").exists()
    ):
        raise ValueError(
            f"{harbor_task.name!r}: docker-compose.yaml declares no `main` "
            "service, and the task has neither a Dockerfile nor "
            "`[environment].docker_image` to run one from."
        )
    main = config.services[MAIN_SERVICE_NAME] = ComposeService()
    return MAIN_SERVICE_NAME, main


def _harbor_healthcheck_to_compose(
    healthcheck: HealthcheckConfig, *, escape: bool = True
) -> ComposeHealthcheck:
    """Map a Harbor ``[environment].healthcheck`` onto a compose healthcheck.

    Harbor polls the command itself before agent setup, explicitly mirroring
    Docker's HEALTHCHECK semantics, so the fields map one-to-one. Inspect
    brings the environment up with ``docker compose up --wait``, which gates
    readiness on the healthcheck — so the agent no longer starts before the
    services it depends on are ready.

    Harbor's ``command`` is a shell command string, hence ``CMD-SHELL``. With
    ``escape`` it is written for Compose (see ``_compose_literal``).
    """
    command = healthcheck.command
    return ComposeHealthcheck(
        test=["CMD-SHELL", _compose_literal(command) if escape else command],
        interval=_compose_duration(healthcheck.interval_sec),
        timeout=_compose_duration(healthcheck.timeout_sec),
        start_period=_compose_duration(healthcheck.start_period_sec),
        # ``start_interval`` only applies within the start period (in Docker and
        # in Harbor's own loop), so omit it when there is no start period —
        # it would be inert and it needs Docker Engine 25+.
        start_interval=(
            _compose_duration(healthcheck.start_interval_sec)
            if healthcheck.start_period_sec > 0
            else None
        ),
        retries=healthcheck.retries,
    )


def _compose_literal(text: str) -> str:
    """A string as a compose value that Compose takes as written.

    Compose substitutes a ``$`` reference in every value it is handed, from the
    host environment, and ``$$`` is its escape for one ``$``.
    """
    return text.replace("$", "$$")


def _compose_duration(seconds: float) -> str:
    r"""Render a Harbor ``*_sec`` float as a compose duration string.

    Emits whole units only: Inspect's compose duration parser matches
    ``(\d+)([a-z]+)``, so a fractional string like ``"5.5s"`` would silently
    parse as ``5s`` (and ``"5.0s"`` as ``0s``, since ``5`` isn't followed by a
    unit), skewing the ``up --wait`` timeout.
    """
    milliseconds = round(seconds * 1000)
    if milliseconds % 1000 == 0:
        return f"{milliseconds // 1000}s"
    return f"{milliseconds}ms"


def _create_gpu_deploy_config(
    gpus: int | None, gpu_types: list[str] | None, *, escape: bool = True
) -> ComposeDeploy | None:
    """Create GPU deployment configuration for ComposeService.

    Args:
        gpus: Number of GPUs to reserve (None or 0 means no GPUs).
        gpu_types: List of acceptable GPU types (e.g., ['H100', 'A100']).
                   Stored in device options for informational purposes.
        escape: Write the types for Compose (see ``_compose_literal``).

    Returns:
        ComposeDeploy configuration with GPU reservations, or None if no GPUs.
    """
    if gpus is None or gpus <= 0:
        return None

    device_options = {}
    if gpu_types:
        # Store GPU types in options for potential use by sandbox providers
        joined = ",".join(gpu_types)
        device_options["gpu_types"] = _compose_literal(joined) if escape else joined

    device_reservation = ComposeDeviceReservation(
        count=gpus,
        capabilities=["gpu"],
        options=device_options if device_options else None,
    )

    return ComposeDeploy(
        resources=ComposeResourceConfig(
            reservations=ComposeResourceReservations(devices=[device_reservation])
        )
    )


def _expand_compose_vars(
    text: str,
    harbor_task: HarborTask,
    cpus: float | None,
    memory_mb: int | None,
    main_image: Callable[[], str] | None = None,
    task_env: dict[str, str] | None = None,
    *,
    allow: frozenset[str] = frozenset(),
    blank_host: bool = False,
    withheld: set[str] | None = None,
    escape_host_values: bool = True,
) -> str:
    """Expand ``${VAR}`` and ``${VAR:-default}`` references in a compose file value.

    ``harbor_to_compose_config`` calls this on each string value of the parsed
    file (see ``_expand_in_tree``), so a substituted value is never parsed as
    YAML. ``$$`` is Compose's escape for a literal ``$``. It is left as
    written, so the converted file keeps it, and a sandbox provider that runs
    the file through Compose passes ``$${VAR}`` to the container as the
    literal text ``${VAR}``.

    ``ENV_*_PATH`` are the container-side log directories. ``HOST_*_PATH``,
    the host side of the same mounts in Harbor, expand to the named volumes
    in ``_LOG_VOLUMES`` (see there for why).

    ``main_image`` returns the name ``${MAIN_IMAGE_NAME}`` expands to and is
    called only when the file references it, because deriving the name hashes
    the environment directory. It and ``task_env`` are derived here when not
    given; callers that already have them pass them in so neither is worked
    out a second time.

    A variable that is none of the above is read from the host environment
    only when ``allow`` names it. A reference to any other variable becomes
    its ``:-default`` when it has one and is left as written when it has
    none, for the caller to refuse. One pass is made, so a reference that a
    default leaves behind is left as written too. With ``blank_host``,
    ``_HOST_VALUE`` is written in place of each value read from the host
    environment that is not empty. With ``escape_host_values``, any other
    value read from the host is written for Compose (see
    ``_compose_literal``).
    ``withheld``, when given, gains each variable that is set in the host
    environment, is not in ``allow``, and whose reference became its default.
    """
    if "${" not in text:
        return text

    env_dir = str(harbor_task.paths.environment_dir)
    paths = EnvironmentPaths()

    var_map: dict[str, str] = {
        "CONTEXT_DIR": env_dir,
        "HOST_VERIFIER_LOGS_PATH": _LOG_VOLUMES["VERIFIER_LOGS"],
        "HOST_AGENT_LOGS_PATH": _LOG_VOLUMES["AGENT_LOGS"],
        "HOST_ARTIFACTS_PATH": _LOG_VOLUMES["ARTIFACTS"],
        "ENV_VERIFIER_LOGS_PATH": str(paths.verifier_dir),
        "ENV_AGENT_LOGS_PATH": str(paths.agent_dir),
        "ENV_ARTIFACTS_PATH": str(paths.artifacts_dir),
    }
    if cpus is not None:
        var_map["CPUS"] = str(int(cpus))
    if memory_mb is not None:
        var_map["MEMORY"] = f"{memory_mb}M"

    verifier_env = harbor_task.config.verifier.env
    if "TEST_DIR" in verifier_env:
        var_map["TEST_DIR"] = _verifier_test_dir(
            verifier_env["TEST_DIR"],
            allow,
            blank_host=blank_host,
            escape_host_values=escape_host_values,
        )
    else:
        var_map["TEST_DIR"] = str(paths.tests_dir)

    if task_env is None:
        task_env = _resolve_task_env(
            harbor_task, allow, escape_host_values=escape_host_values
        )
    for key, value in task_env.items():
        var_map.setdefault(key, value)
    if main_image is None:
        main_image = functools.cache(functools.partial(_image_name, harbor_task))

    def _replace(match: re.Match[str]) -> str:
        body = match.group(1)
        if body is None:  # the ``$$`` escape
            return match.group(0)
        if ":-" in body:
            var_name, default = body.split(":-", 1)
        else:
            var_name, default = body, None
        if var_name == "MAIN_IMAGE_NAME":
            return main_image()
        if var_name in var_map:
            return var_map[var_name]
        if var_name in allow and var_name in os.environ:
            value = os.environ[var_name]
            if blank_host and value:
                return _HOST_VALUE
            return _compose_literal(value) if escape_host_values else value
        if default is not None:
            if withheld is not None and var_name not in allow:
                if var_name in os.environ:
                    withheld.add(var_name)
            return default
        return match.group(0)

    return re.sub(r"\$\$|\$\{([^}]+)}", _replace, text)


def _verifier_test_dir(
    written: str, allow: frozenset[str], *, blank_host: bool, escape_host_values: bool
) -> str:
    """What ``${TEST_DIR}`` in a compose file stands for when the task sets it.

    ``[verifier].env`` may write ``TEST_DIR`` as a template. The compose file
    gets the value the verifier gets: the host's for an allowed variable that
    is set, written as ``_expand_compose_vars`` writes any host value, and
    else the default. A template that has neither stays as written.
    """
    resolved, from_host, _, _ = resolve_env_templates({"TEST_DIR": written}, allow)
    value = resolved.get("TEST_DIR", written)
    if not from_host:
        return value
    if blank_host and value:
        return _HOST_VALUE
    return _compose_literal(value) if escape_host_values else value


def _expand_in_tree(node: Any, expand: Callable[[str], str]) -> Any:
    """Apply ``expand`` to every string value of a parsed compose file.

    Mapping keys are left as written, as in Compose. A node the file reuses
    through a YAML alias is expanded once and stays shared, so the walk is as
    long as the file rather than as long as the aliases spell out.
    """
    done: dict[int, Any] = {}

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return expand(item)
        if not isinstance(item, dict | list):
            return item
        if id(item) in done:
            return done[id(item)]
        if isinstance(item, dict):
            result: Any = {}
            done[id(item)] = result
            for key, value in item.items():
                result[key] = walk(value)
        else:
            result = []
            done[id(item)] = result
            result.extend(walk(value) for value in item)
        return result

    return walk(node)


def _declares_network_mode(network_mode: str | None) -> bool:
    """Whether a service's ``network_mode`` is networking of its own.

    An empty value is not. Neither is one that still holds a ``$`` after
    ``_expand_compose_vars``: the variable is not set, or the reference is in
    a form only Compose expands (``$VAR``, ``${VAR-default}``), so the mode
    the service would get is not known here.
    """
    return bool(network_mode) and "$" not in network_mode


def _is_no_network(env_config: EnvironmentConfig) -> bool:
    """Whether an environment should run with no network access.

    Only ``no-network`` isolates the environment. ``allowlist`` cannot be
    enforced in a plain compose project (that's Harbor's egress sidecar), so
    it is treated like ``public``; the loader warns about the degraded
    fidelity. The deprecated ``allow_internet = false`` needs no special
    handling here: Harbor's ``TaskConfig`` validator migrates it to
    ``network_mode = no-network`` (and clears the boolean), so a legacy task
    is isolated through the ``network_mode`` check below.
    """
    return env_config.network_mode == NetworkMode.NO_NETWORK

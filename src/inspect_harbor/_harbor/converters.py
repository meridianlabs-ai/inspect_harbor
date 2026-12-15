"""Converters for Harbor tasks to Inspect AI structures."""

import functools
import logging
import os
import re
from collections.abc import Callable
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
from inspect_harbor._harbor.sandbox_utils import resolve_env_vars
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


def harbor_to_compose_config(
    harbor_task: HarborTask,
    override_cpus: int | None = None,
    override_memory_mb: int | None = None,
    override_gpus: int | None = None,
    *,
    image_tag: Callable[[], str] | None = None,
) -> ComposeConfig:
    """Convert Harbor task environment to Inspect ComposeConfig.

    Args:
        harbor_task: The Harbor task to convert.
        override_cpus: Override the number of CPUs for the default service.
        override_memory_mb: Override the memory (in MB) for the default service.
        override_gpus: Override the number of GPUs for the default service.
        image_tag: Returns the tag for the image built from ``environment/``.
            Called only when a service needs the tag. Defaults to the
            content-hash tag of ``environment/``, derived at most once.

    Returns:
        ComposeConfig: The compose configuration for the task.
    """
    env_dir = harbor_task.paths.environment_dir
    compose_yaml_path = env_dir / "docker-compose.yaml"
    env_config = harbor_task.config.environment

    cpus, memory_mb, gpus = effective_resources(
        env_config, override_cpus, override_memory_mb, override_gpus
    )
    gpu_deploy = _create_gpu_deploy_config(gpus, env_config.gpu_types)

    # The image tag hashes every file in the environment directory, so derive
    # it only when a service needs it, and then once. The task env touches the
    # host environment; resolve it once too.
    main_image = image_tag or functools.cache(
        functools.partial(_image_name, harbor_task)
    )
    task_env = _resolve_task_env(harbor_task)

    if compose_yaml_path.exists():
        with open(compose_yaml_path, encoding="utf-8") as f:
            raw_yaml = f.read()
        raw_yaml = _expand_compose_vars(
            raw_yaml, harbor_task, cpus, memory_mb, main_image, task_env
        )
        compose_dict = yaml.safe_load(raw_yaml)
        compose_config = ComposeConfig(**compose_dict)
    else:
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
        _complete_main_service(default_service, harbor_task)
    _anchor_build_contexts(compose_config, Path(env_dir))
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
    if gpu_deploy:
        default_service.deploy = gpu_deploy
    if env_config.healthcheck is not None:
        if default_service.healthcheck is None:
            default_service.healthcheck = _harbor_healthcheck_to_compose(
                env_config.healthcheck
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

    _resolve_log_volumes(
        compose_config,
        harbor_task.name,
        main=default_service if default_name == MAIN_SERVICE_NAME else None,
    )

    return compose_config


def harbor_task_to_sample(
    harbor_task: HarborTask,
    sandbox_env_name: str = "docker",
    override_cpus: int | None = None,
    override_memory_mb: int | None = None,
    override_gpus: int | None = None,
    sample_id: str | None = None,
) -> Sample:
    """Convert a Harbor task to an Inspect AI Sample.

    Args:
        harbor_task: The Harbor task to convert.
        sandbox_env_name: Sandbox environment name (default: ``docker``).
        override_cpus: Override the number of CPUs for the environment.
        override_memory_mb: Override the memory (in MB) for the environment.
        override_gpus: Override the number of GPUs for the environment.
        sample_id: Override the resulting ``Sample.id``. Defaults to
            ``harbor_task.name`` when ``None``. Used by the loader to
            disambiguate samples whose Harbor names collide.

    Returns:
        Sample: Inspect AI sample with sandbox configuration.
    """
    # The agent's service and a verifier that runs the agent's image share
    # one tag, so the environment directory is hashed at most once for both.
    environment_image_tag = functools.cache(functools.partial(_image_name, harbor_task))
    compose_config = harbor_to_compose_config(
        harbor_task,
        override_cpus=override_cpus,
        override_memory_mb=override_memory_mb,
        override_gpus=override_gpus,
        image_tag=environment_image_tag,
    )

    metadata: dict[str, Any] = {
        "task_name": harbor_task.name,
        "task_dir": str(harbor_task.task_dir),
        "test_path": str(harbor_task.paths.test_path),
        "tests_dir": str(harbor_task.paths.tests_dir),
        "solution_dir": str(harbor_task.paths.solution_dir),
        "solve_path": str(harbor_task.paths.solve_path),
        "verifier_timeout_sec": harbor_task.config.verifier.timeout_sec,
        "verifier_env": harbor_task.config.verifier.env,
        "solution_env": harbor_task.config.solution.env,
        "verifier_user": _user_to_str(harbor_task.config.verifier.user),
        "agent_user": _user_to_str(harbor_task.config.agent.user),
        "harbor_config": harbor_task.config.model_dump(),
    }

    if harbor_task.config.task is not None:
        package_info = harbor_task.config.task
        metadata["package_name"] = package_info.name
        metadata["package_description"] = package_info.description
        metadata["package_keywords"] = list(package_info.keywords)
        metadata["package_authors"] = [a.model_dump() for a in package_info.authors]

    # Imported here because verifier_plan builds its compose config with this
    # module's helpers.
    from inspect_harbor._harbor.verifier_plan import (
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

    Returns:
        ComposeConfig: A config with one ``default`` service.
    """
    cpus, memory_mb, gpus = effective_resources(
        env_config, override_cpus, override_memory_mb, override_gpus
    )
    # Resolve ``${VAR}`` / ``${VAR:-default}`` references.
    resolved_env: dict[str, str | None] | None = (
        {k: v for k, v in resolve_env_vars(env_config.env).items()}
        if env_config.env and resolve_env
        else None
    )
    service = ComposeService(
        # Use prebuilt image if specified, otherwise tag our build output
        # with a deterministic name derived from its content.
        image=env_config.docker_image or image_tag(),
        # Use Dockerfile if it exists and no prebuilt image specified
        build=(
            ComposeBuild(context=str(env_dir))
            if (env_dir / "Dockerfile").exists() and not env_config.docker_image
            else None
        ),
        cpus=cpus,
        mem_limit=f"{memory_mb}m" if memory_mb is not None else None,
        command="tail -f /dev/null",
        init=True,
        network_mode={"none": "none", "bridge": "bridge", "project": None}[network],
        deploy=_create_gpu_deploy_config(gpus, env_config.gpu_types),
        environment=resolved_env,
        healthcheck=(
            _harbor_healthcheck_to_compose(env_config.healthcheck)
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


def _resolve_task_env(harbor_task: HarborTask) -> dict[str, str]:
    """``[environment].env`` with its ``${VAR}`` templates resolved.

    Harbor resolves these when the environment starts, so an unset host
    variable fails that trial. We resolve at task construction, which fails the
    dataset load instead; that is deliberate (a missing key is a setup error
    better caught before an eval is launched), but the error has to say which
    task and which variable.
    """
    try:
        return resolve_env_vars(harbor_task.config.environment.env)
    except ValueError as e:
        raise ValueError(
            f"{harbor_task.name!r}: cannot resolve `[environment].env`: {e}"
        ) from e


def _user_to_str(user: str | int | None) -> str | None:
    """Coerce Harbor's ``user`` config (str | int | None) to Inspect's ``str | None``."""
    return str(user) if user is not None else None


def _complete_main_service(main: ComposeService, harbor_task: HarborTask) -> None:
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
                main.image = docker_image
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
    directory, so every service's context is made absolute here. Absolute
    paths, URLs and contexts that still hold a ``${VAR}`` are left as written.
    """
    for service in config.services.values():
        if isinstance(service.build, str):
            service.build = _anchor_build_context(service.build, environment_dir)
        elif service.build is not None:
            service.build.context = _anchor_build_context(
                service.build.context or ".", environment_dir
            )


def _anchor_build_context(context: str, environment_dir: Path) -> str:
    """One build context, absolute when it was a relative local path."""
    if "$" in context or "://" in context or context.startswith(("git@", "~")):
        return context
    if os.path.isabs(context):
        return context
    return os.path.normpath(environment_dir / context)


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


def _resolve_log_volumes(
    config: ComposeConfig, task_name: str, main: ComposeService | None = None
) -> None:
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
    not translated: it is dropped with a warning rather than left to fail at
    ``compose up``.

    ``main``, when it is the agent's service, also gets each log volume that
    another service mounts (see ``_share_log_volumes_with_main``).
    """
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
                logger.warning(
                    "%r: dropping mount %r on service %r; it mounts a subpath of a "
                    "Harbor host log directory, which inspect_harbor maps to the "
                    "named volume %r. Subpath mounts are not translated.",
                    task_name,
                    source,
                    service_name,
                    root,
                )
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
    """The source of a mount; ``None`` for a single-field short-form mount."""
    if isinstance(mount, str):
        parts = mount.split(":")
        return parts[0] if len(parts) > 1 else None
    return mount.source


def _mount_target(mount: str | ComposeVolumeMount) -> PurePosixPath | None:
    """The container path of a mount, in either form."""
    if isinstance(mount, str):
        parts = mount.split(":")
        target = parts[1] if len(parts) > 1 else parts[0]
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
    healthcheck: HealthcheckConfig,
) -> ComposeHealthcheck:
    """Map a Harbor ``[environment].healthcheck`` onto a compose healthcheck.

    Harbor polls the command itself before agent setup, explicitly mirroring
    Docker's HEALTHCHECK semantics, so the fields map one-to-one. Inspect
    brings the environment up with ``docker compose up --wait``, which gates
    readiness on the healthcheck — so the agent no longer starts before the
    services it depends on are ready.

    Harbor's ``command`` is a shell command string, hence ``CMD-SHELL``.
    """
    return ComposeHealthcheck(
        test=["CMD-SHELL", healthcheck.command],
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
    gpus: int | None, gpu_types: list[str] | None
) -> ComposeDeploy | None:
    """Create GPU deployment configuration for ComposeService.

    Args:
        gpus: Number of GPUs to reserve (None or 0 means no GPUs).
        gpu_types: List of acceptable GPU types (e.g., ['H100', 'A100']).
                   Stored in device options for informational purposes.

    Returns:
        ComposeDeploy configuration with GPU reservations, or None if no GPUs.
    """
    if gpus is None or gpus <= 0:
        return None

    device_options = {}
    if gpu_types:
        # Store GPU types in options for potential use by sandbox providers
        device_options["gpu_types"] = ",".join(gpu_types)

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
    raw_yaml: str,
    harbor_task: HarborTask,
    cpus: float | None,
    memory_mb: int | None,
    main_image: Callable[[], str] | None = None,
    task_env: dict[str, str] | None = None,
) -> str:
    """Expand ``${VAR}`` and ``${VAR:-default}`` references in a Harbor docker-compose.yaml.

    ``ENV_*_PATH`` are the container-side log directories. ``HOST_*_PATH``,
    the host side of the same mounts in Harbor, expand to the named volumes
    in ``_LOG_VOLUMES`` (see there for why).

    ``main_image`` returns the name ``${MAIN_IMAGE_NAME}`` expands to and is
    called only when the file references it, because deriving the name hashes
    the environment directory. It and ``task_env`` are derived here when not
    given; callers that already have them pass them in so neither is worked
    out a second time.
    """
    if "${" not in raw_yaml:
        return raw_yaml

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
        var_map["TEST_DIR"] = verifier_env["TEST_DIR"]
    else:
        var_map["TEST_DIR"] = str(paths.tests_dir)

    if task_env is None:
        task_env = _resolve_task_env(harbor_task)
    for key, value in task_env.items():
        var_map.setdefault(key, value)
    if main_image is None:
        main_image = functools.cache(functools.partial(_image_name, harbor_task))

    def _replace(match: re.Match[str]) -> str:
        body = match.group(1)
        if ":-" in body:
            var_name, default = body.split(":-", 1)
        else:
            var_name, default = body, None
        if var_name == "MAIN_IMAGE_NAME":
            return main_image()
        if var_name in var_map:
            return var_map[var_name]
        if var_name in os.environ:
            return os.environ[var_name]
        if default is not None:
            return default
        return match.group(0)

    return re.sub(r"\$\{([^}]+)}", _replace, raw_yaml)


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

"""Resolve, at load time, the environment a separate-mode verifier runs in.

A task whose verifier runs separately (``[verifier].environment_mode =
"separate"``, or a ``[verifier.environment]`` table) is graded in its own
environment rather than the agent's. ``resolve_verifier_plan`` works out
everything needed to start that environment and stores it as a
``VerifierPlan``, which ``harbor_task_to_sample`` puts in sample metadata.

We follow Harbor's rules:

* **Image.** The effective config is ``[verifier.environment]``, or a copy of
  ``[environment]`` when that table is absent. The image is the first match
  of: (A) ``docker_image`` in ``[verifier.environment]``; (B) a ``Dockerfile``
  or ``docker-compose.yaml`` in ``tests/``, built from ``tests/``; (C) the
  agent's image or ``environment/`` build. A and B images already contain the
  tests; C has them uploaded to ``/tests``.
* **Network.** The baseline is the effective config's ``network_mode``;
  ``[verifier].network_mode``, when set, replaces it.

Design notes, where inspect_harbor decides for itself:

* The plan is resolved at load because case C reads which fields
  ``[verifier.environment]`` set explicitly, and that is lost once the config
  has been through sample metadata.
* What inspect_harbor cannot run is recorded in ``VerifierPlan.refusals``
  for the loader to act on, rather than raised. The build directory is
  hashed (for the image's content-hash tag) only when the verifier's image
  is built from a ``Dockerfile`` in it; when hashing fails the plan has no
  ``image_tag`` and a ``REFUSAL_UNREADABLE_BUILD_DIR`` refusal, so the task
  still loads.
* The verifier's service has no healthcheck: an ``[environment]``
  healthcheck gates the agent's environment, not the verifier's.
* The verifier is one container. A ``docker-compose.yaml`` in ``tests/`` is
  honoured only as a hardening overlay: one ``main`` service whose keys are
  among ``network_mode: none``, ``init: true``, a positive ``pids_limit``,
  ``cap_drop`` and ``security_opt: [no-new-privileges]``. It is laid over
  the case A image or over the image built from the ``Dockerfile`` beside
  it in case B (maintainer decision, 2026-12-15), so that the restrictions
  the task declares are applied. Any other compose file in the verifier's
  directory is refused, including one that repeats a mapping key (the
  later value would replace the earlier one), has a key that is not a
  string, or uses a YAML merge key (maintainer decision, 2026-12-17). In case C that directory is
  ``environment/``, so a task that reuses the agent's environment is
  refused when that environment has a compose file.
* Verifier evidence comes from the main service only: a collect hook or an
  artifact that names another service is refused.
* The verifier gets its network policy from the start. ``public`` and
  ``allowlist`` both map to the compose project's own network, so the
  verifier does not share a network with the agent; an allowlist is not
  enforced (``allowlist_degraded``), except one that names no host, which
  allows no egress and so runs with no network. When the ``env`` tables of a
  verifier with an unenforced allowlist reference host variables, their
  names are recorded in ``unenforced_allowlist_host_vars``. Nothing here
  refuses that combination: ``REFUSAL_UNENFORCED_ALLOWLIST`` and
  ``ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR`` name the refusal and the opt-in
  for the code that runs the plan, since the opt-in belongs to the run and
  the plan is stored with the sample.
* Allowed hosts are stored as Harbor normalises them (lower case, no
  trailing dot, compressed IPv6 addresses and CIDR ranges). Host entries
  are not validated: one Harbor would reject is kept.
* Artifacts are planned by inspect_harbor's own rules. ``/logs/artifacts``
  comes first unless the task lists it itself (compared as written, apart
  from trailing slashes), then the task's ``artifacts`` entries, each to be
  restored at its source path in the verifier. An entry claims its
  ``destination``, or its source without the leading slash; an entry whose
  claim equals or nests with the claim of an earlier entry that is kept is
  skipped, and a skipped entry is not moved to the verifier.
* Artifact sources are stored with a single leading slash and no trailing
  one. An artifact that overlaps ``/tests`` or ``/logs/verifier``, or is
  ``/``, is marked to be skipped, so restoring an artifact never writes into
  the tests or the reward directory directly. Entries keep the task's
  order, and are restored in it: sources may nest when their claims do not,
  and the later entry then replaces what the earlier one put at its path.
  Artifacts restored elsewhere (for example over interpreter or library
  paths) can still change what the grader runs; which paths a task collects
  is part of its design.
* A relative artifact source is refused: the verifier restores each
  artifact at an absolute path.
* ``${VAR}`` references in environment tables are kept unresolved, so host
  values never reach sample metadata.
"""

from collections.abc import Callable, Hashable
from enum import Enum
from ipaddress import ip_address, ip_network
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from inspect_harbor._harbor.converters import (
    effective_resources,
    environment_compose_config,
)
from inspect_harbor._harbor.converters import image_tag as content_image_tag
from inspect_harbor._harbor.models import (
    MAIN_SERVICE_NAME,
    ArtifactConfig,
    EnvironmentConfig,
    NetworkMode,
    TaskConfig,
    TaskOS,
)
from inspect_harbor._harbor.paths import EnvironmentPaths
from inspect_harbor._harbor.sandbox_utils import (
    host_env_var_names,
    literal_env_values,
)
from inspect_harbor._harbor.task_dir import HarborTask

VERIFIER_PLAN_VERSION = 1
# The longest one string of a process's environment may be, with its
# terminator, on Linux.
_MAX_ENV_ENTRY_BYTES = 128 * 1024
# All the entries together; a container does not start with about twice
# this.
_MAX_ENV_BYTES = 1024 * 1024
_YAML_RESOLVER = yaml.resolver.Resolver()
VERIFIER_PLAN_METADATA_KEY = "verifier_plan"
ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR = "INSPECT_HARBOR_ALLOW_UNENFORCED_ALLOWLIST"

REFUSAL_SIDECAR_EVIDENCE = (
    "a collect hook or artifact names a service other than main; verifier "
    "evidence is collected from the main service only"
)
REFUSAL_VERIFIER_COMPOSE = (
    "the verifier environment has a docker-compose.yaml; compose is not "
    "supported for the verifier, except a file that only hardens the one "
    "main service, over a verifier docker_image or the Dockerfile beside it"
)
REFUSAL_VERIFIER_MULTI_SERVICE = (
    "the verifier environment's docker-compose.yaml defines more than one "
    "service; the verifier runs as a single container"
)
REFUSAL_MISSING_TEST_SCRIPT = (
    "the verifier uses the task environment's image, so tests/test.sh must "
    "exist to be uploaded, and it does not"
)
VERIFIER_ENVIRONMENT_ENV_TABLE = "`[verifier.environment].env`"
"""Name, in errors, of the ``env`` table of a separate verifier's own environment."""

REFUSAL_WINDOWS = "the verifier environment declares os = 'windows'"
REFUSAL_UNREADABLE_BUILD_DIR = (
    "the directory the verifier's image is built from could not be read to "
    "tag the image"
)
"""Prefix of the refusal; the stored entry ends with ``: <error>``."""
REFUSAL_CPUS = "the verifier environment's cpus value is too large to use"
REFUSAL_NO_IMAGE = (
    "the verifier has no image to run: no docker_image is set and the "
    "directory it would be built from has no Dockerfile"
)
REFUSAL_RELATIVE_ARTIFACT = (
    "an artifact source is a relative path; a separate verifier needs "
    "absolute artifact paths"
)
REFUSAL_CONTAINER_ENV = (
    "the verifier environment's env has entries that cannot be set on the "
    "verifier's container as they are written (a name that is empty, has "
    "'=' or ends in white space; a name or value that has a NUL character "
    "or is text YAML cannot load, such as '=', '<<' or '0000-00-00'; a name "
    "and value of 128 KiB or more; or entries of 1 MiB or more in all)"
)
"""Prefix of the refusal; the stored entry ends with ``: <names>``."""
REFUSAL_UNENFORCED_ALLOWLIST = (
    "the verifier asks for a network allowlist, which is not enforced, and "
    "its environment refers to host variables that host_env_allow names; set "
    f"{ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR}=1 to run it with open network access"
)

SKIP_IS_ROOT = "is the filesystem root"
SKIP_OVERLAPS_TESTS = "overlaps /tests"
SKIP_OVERLAPS_VERIFIER_LOGS = "overlaps /logs/verifier"
SKIP_CLAIM_CONFLICT = "claims a destination an earlier artifact already claims"

_COMPOSE_FILENAME = "docker-compose.yaml"
_STR_TAG = "tag:yaml.org,2002:str"
_MAX_PIDS_LIMIT = 4194304
"""Linux's upper bound for ``kernel.pid_max``."""
_NO_NEW_PRIVILEGES = frozenset(
    {"no-new-privileges", "no-new-privileges:true", "no-new-privileges=true"}
)


class _UniqueKeyLoader(yaml.SafeLoader):
    """A safe YAML loader that rejects a repeated or non-string mapping key."""

    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[Hashable, Any]:
        # Only string keys are accepted, so that two keys are the same key
        # exactly when their text is the same. A key of another type could
        # be built into a value equal to an earlier key's (``!!value main``
        # becomes the string ``main``; ``1`` and ``0x1`` the same number) and
        # replace it. That also rejects a merge key (``<<``, or any key
        # tagged as one): which of two merged values wins is not the same
        # for every YAML reader, and the weaker one could be taken.
        keys = [key.value for key, _ in node.value]
        if any(
            not isinstance(key, yaml.ScalarNode) or key.tag != _STR_TAG
            for key, _ in node.value
        ) or len(set(keys)) != len(keys):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                "a mapping key is repeated or is not a string",
                node.start_mark,
            )
        return super().construct_mapping(node, deep=deep)


class VerifierImageSource(str, Enum):
    """Where a separate verifier's image comes from, in order of precedence."""

    IMAGE = "image"
    """Case A: ``docker_image`` in ``[verifier.environment]``."""

    TESTS_BUILD = "tests_build"
    """Case B: built from ``tests/`` (a Dockerfile or compose file there)."""

    AGENT_ENVIRONMENT = "agent_environment"
    """Case C: the agent's image or ``environment/`` build."""


class PlannedArtifact(ArtifactConfig):
    """An artifact entry of a verifier plan.

    Attributes:
        source: The entry's source. An absolute source has one leading slash
            and no trailing one.
        destination: As in the task's entry.
        exclude: As in the task's entry.
        service: As in the task's entry. Keys of the task's entry other than
            these four are not copied to the plan.
        skip_reason: Why the entry must not be transferred to the verifier,
            or ``None`` when it should be.
    """

    skip_reason: str | None = None


class VerifierPlan(BaseModel):
    """Everything needed to start and run one task's separate verifier.

    Stored in sample metadata as ``model_dump(mode="json")`` and rebuilt with
    ``model_validate``.

    Attributes:
        version: Format of the stored plan (``VERIFIER_PLAN_VERSION``).
        source: Which rule chose the image (case A, B or C).
        build_dir: Host directory the environment is defined in: ``tests/``
            for A and B, ``environment/`` for C. It need not exist when
            ``docker_image`` is set.
        docker_image: Prebuilt image to run, or ``None`` when the image is
            built from ``build_dir``.
        image_tag: Content-hash tag of the image built from ``build_dir``,
            or ``None`` when nothing is built or the directory could not be
            hashed (then ``refusals`` says so). The service in ``compose``
            has no ``image`` in either of those cases unless
            ``docker_image`` is set.
        tests_bundled: Whether the image already contains the tests (A and
            B). When ``False`` (C), ``tests/`` is uploaded to ``/tests``.
        network_mode: The verifier's Harbor network policy while it verifies.
        allowed_hosts: Hosts of that policy when it is ``allowlist``.
        network: How the verifier is connected: ``"none"`` for no network,
            ``"project"`` for the compose project's own network.
        allowlist_degraded: ``True`` when the policy is ``allowlist`` and the
            verifier runs with open egress.
        unenforced_allowlist_host_vars: Names of the host variables that
            ``env_raw`` and ``container_env_raw`` reference, when
            ``allowlist_degraded``; empty otherwise. The
            ``REFUSAL_UNENFORCED_ALLOWLIST`` condition holds when the run's
            ``host_env_allow`` names one of them.
        user: ``[verifier].user`` as a string, or ``None`` for the image's
            default user.
        timeout_sec: ``[verifier].timeout_sec``, the limit on the test script.
        start_timeout_sec: ``[environment].build_timeout_sec``, the limit on
            building and starting the verifier environment.
        env_raw: ``[verifier].env`` for the test script, ``${VAR}``
            references unresolved.
        container_env_raw: The effective environment config's ``env`` for the
            container, ``${VAR}`` references unresolved. Not in ``compose``.
        workdir: The effective environment config's ``workdir``.
        cpus: CPUs after overrides.
        memory_mb: Memory after overrides and the 6 GiB floor.
        gpus: GPUs after overrides.
        storage_mb: The effective environment config's ``storage_mb``.
        artifacts: What to move from the agent's environment, in order:
            ``/logs/artifacts`` first unless the task lists it, then the
            task's entries. Entries with a ``skip_reason`` are not moved.
        compose: A one-service compose config (``ComposeConfig`` dumped to
            JSON) for the verifier, without container environment variables.
        refusals: Reasons inspect_harbor cannot run this verifier. Empty when
            it can for all this module checks. Each is one of the
            ``REFUSAL_*`` constants, except that
            ``REFUSAL_UNREADABLE_BUILD_DIR`` and ``REFUSAL_CONTAINER_ENV``
            are followed by ``: <detail>`` and
            ``REFUSAL_UNENFORCED_ALLOWLIST`` is never added here.
    """

    version: int = VERIFIER_PLAN_VERSION
    source: VerifierImageSource
    build_dir: str
    docker_image: str | None = None
    image_tag: str | None = None
    tests_bundled: bool
    network_mode: NetworkMode
    allowed_hosts: list[str] = Field(default_factory=list)
    network: Literal["none", "project"]
    allowlist_degraded: bool = False
    unenforced_allowlist_host_vars: list[str] = Field(default_factory=list)
    user: str | None = None
    timeout_sec: float
    start_timeout_sec: float
    env_raw: dict[str, str] = Field(default_factory=dict)
    container_env_raw: dict[str, str] = Field(default_factory=dict)
    workdir: str | None = None
    cpus: float | None = None
    memory_mb: int | None = None
    gpus: int | None = None
    storage_mb: int | None = None
    artifacts: list[PlannedArtifact] = Field(default_factory=list)
    compose: dict[str, Any]
    refusals: list[str] = Field(default_factory=list)


def resolve_verifier_plan(
    task: HarborTask,
    *,
    override_cpus: int | None = None,
    override_memory_mb: int | None = None,
    override_gpus: int | None = None,
    environment_image_tag: Callable[[], str] | None = None,
) -> VerifierPlan | None:
    """Resolve the plan for a task's separate verifier.

    Args:
        task: The loaded task.
        override_cpus: Override the number of CPUs, as for the agent.
        override_memory_mb: Override the memory (in MB), as for the agent.
        override_gpus: Override the number of GPUs, as for the agent.
        environment_image_tag: Returns the content-hash tag of the image
            built from ``environment/``, for a caller that already has it.
            Called only when the verifier builds that image (case C).
            Defaults to hashing the directory here.

    Returns:
        The plan, or ``None`` when the verifier shares the agent's
        environment. Unsupported shapes, and a build directory whose
        hashing fails, are listed in ``refusals`` instead of being raised.
    """
    config = task.config
    if config.verifier_runs_separately() is not True:
        return None

    source, build_dir, env_config = _resolve_environment(task)
    overlay, compose_refusal = _resolve_compose_file(source, build_dir)
    network_mode, allowed_hosts = _resolve_network_policy(config, env_config)
    network: Literal["none", "project"] = (
        "none"
        if network_mode is NetworkMode.NO_NETWORK
        # An allowlist that names no host allows no egress.
        or (network_mode is NetworkMode.ALLOWLIST and not allowed_hosts)
        or overlay.get("network_mode") == "none"
        else "project"
    )
    allowlist_degraded = network_mode is NetworkMode.ALLOWLIST and network != "none"
    cpus_refused = False
    if override_cpus is None and env_config.cpus is not None:
        try:
            float(env_config.cpus)
        except OverflowError:
            cpus_refused = True
            env_config = env_config.model_copy(update={"cpus": None})
    cpus, memory_mb, gpus = effective_resources(
        env_config, override_cpus, override_memory_mb, override_gpus
    )
    artifacts = _plan_artifacts(config.artifacts)
    if (
        source is not VerifierImageSource.AGENT_ENVIRONMENT
        or environment_image_tag is None
    ):
        # Case C passes the agent's docker_image so the tag, and with it the
        # built image, is the one the agent's environment already has.
        def build_image_tag() -> str:
            return content_image_tag(build_dir, env_config.docker_image)
    else:
        build_image_tag = environment_image_tag
    # Tagging reads every file of the build directory, so it is done only
    # for a directory an image is built from. A failure of the hash is
    # recorded as a refusal rather than raised.
    builds_image = not env_config.docker_image and (build_dir / "Dockerfile").is_file()
    tag_failure: str | None = None

    def image_tag_or_placeholder() -> str:
        nonlocal tag_failure
        if not builds_image:
            return ""
        try:
            return build_image_tag()
        except OSError as exc:
            tag_failure = f"{REFUSAL_UNREADABLE_BUILD_DIR}: {exc}"
        except OverflowError:
            tag_failure = f"{REFUSAL_UNREADABLE_BUILD_DIR}: a file is too large"
        except ValueError:
            # A file name that is not valid UTF-8 cannot be hashed.
            tag_failure = (
                f"{REFUSAL_UNREADABLE_BUILD_DIR}: a file name is not valid UTF-8"
            )
        return ""

    compose = environment_compose_config(
        build_dir,
        # The healthcheck gates the agent's environment only.
        env_config.model_copy(update={"healthcheck": None}),
        image_tag_or_placeholder,
        override_cpus=override_cpus,
        override_memory_mb=override_memory_mb,
        override_gpus=override_gpus,
        network=network,
        resolve_env=False,
        # Written as the task has them: ``verifier_compose_config`` escapes
        # the whole config for the provider the verifier starts on.
        escape_task_values=False,
    )
    service = compose.services["default"]
    if not service.image:
        service.image = None
    if "init" in overlay:
        service.init = overlay["init"]
    if "pids_limit" in overlay:
        service.pids_limit = overlay["pids_limit"]
    if "cap_drop" in overlay:
        service.cap_drop = list(overlay["cap_drop"])
    if "security_opt" in overlay:
        service.security_opt = list(overlay["security_opt"])

    refusals: list[str] = []
    if any(hook.service != MAIN_SERVICE_NAME for hook in config.verifier.collect) or (
        any(not _is_main_service(a) for a in artifacts)
    ):
        refusals.append(REFUSAL_SIDECAR_EVIDENCE)
    if compose_refusal is not None:
        refusals.append(compose_refusal)
    if (
        source is VerifierImageSource.AGENT_ENVIRONMENT
        and not task.paths.test_path.is_file()
    ):
        refusals.append(REFUSAL_MISSING_TEST_SCRIPT)
    if env_config.os is TaskOS.WINDOWS:
        refusals.append(REFUSAL_WINDOWS)
    if cpus_refused:
        refusals.append(REFUSAL_CPUS)
    if tag_failure is not None:
        refusals.append(tag_failure)
    elif not service.image and compose_refusal is None:
        refusals.append(REFUSAL_NO_IMAGE)
    if any(not a.source.startswith("/") for a in artifacts):
        refusals.append(REFUSAL_RELATIVE_ARTIFACT)
    bad_env = _unsettable_env_names(env_config.env)
    if bad_env:
        refusals.append(
            f"{REFUSAL_CONTAINER_ENV}: {', '.join(repr(n) for n in bad_env)}"
        )

    user = config.verifier.user
    return VerifierPlan(
        source=source,
        build_dir=str(build_dir),
        docker_image=env_config.docker_image,
        image_tag=service.image if service.build is not None else None,
        tests_bundled=source is not VerifierImageSource.AGENT_ENVIRONMENT,
        network_mode=network_mode,
        allowed_hosts=allowed_hosts,
        network=network,
        allowlist_degraded=allowlist_degraded,
        unenforced_allowlist_host_vars=(
            sorted(
                {
                    *host_env_var_names(config.verifier.env),
                    *host_env_var_names(env_config.env),
                }
            )
            if allowlist_degraded
            else []
        ),
        user=str(user) if user is not None else None,
        timeout_sec=config.verifier.timeout_sec,
        start_timeout_sec=config.environment.build_timeout_sec,
        env_raw=dict(config.verifier.env),
        container_env_raw=dict(env_config.env),
        workdir=env_config.workdir,
        cpus=cpus,
        memory_mb=memory_mb,
        gpus=gpus,
        storage_mb=env_config.storage_mb,
        artifacts=artifacts,
        compose=compose.model_dump(mode="json", exclude_none=True, by_alias=True),
        refusals=refusals,
    )


def _resolve_environment(
    task: HarborTask,
) -> tuple[VerifierImageSource, Path, EnvironmentConfig]:
    """Pick the image source, its directory and the effective config.

    Same order as Harbor's ``resolve_verifier_environment_definition``. The
    ``environment/`` directory of case C need not exist when ``task.toml``
    names a prebuilt ``docker_image``.
    """
    agent_env = task.config.environment
    verifier_env = task.config.verifier.environment
    config = (
        verifier_env if verifier_env is not None else agent_env.model_copy(deep=True)
    )
    tests_dir = task.paths.tests_dir

    if verifier_env is not None and verifier_env.docker_image:
        return (
            VerifierImageSource.IMAGE,
            tests_dir,
            config.model_copy(update={"docker_image": verifier_env.docker_image}),
        )
    if any((tests_dir / name).is_file() for name in ("Dockerfile", _COMPOSE_FILENAME)):
        return (
            VerifierImageSource.TESTS_BUILD,
            tests_dir,
            config.model_copy(update={"docker_image": None}),
        )
    return (
        VerifierImageSource.AGENT_ENVIRONMENT,
        task.paths.environment_dir,
        config.model_copy(
            update={
                "docker_image": agent_env.docker_image,
                # An os the verifier table did not set is the agent's.
                "os": config.os if "os" in config.model_fields_set else agent_env.os,
            }
        ),
    )


def _resolve_compose_file(
    source: VerifierImageSource, build_dir: Path
) -> tuple[dict[str, Any], str | None]:
    """Decide what a compose file in the verifier's directory means.

    Returns:
        The hardening keys to apply to the verifier's service (empty when
        there are none), and the reason the compose file is refused, or
        ``None`` when it is absent or honoured.
    """
    compose_path = build_dir / _COMPOSE_FILENAME
    if not compose_path.is_file():
        return {}, None
    overlay, refusal = _read_hardening_overlay(compose_path)
    if refusal is not None:
        return {}, refusal
    # An overlay hardens an image the task names: the case A image, or the
    # one case B builds from the Dockerfile beside the compose file.
    if source is VerifierImageSource.IMAGE:
        return overlay, None
    if (
        source is VerifierImageSource.TESTS_BUILD
        and (build_dir / "Dockerfile").is_file()
    ):
        return overlay, None
    return {}, REFUSAL_VERIFIER_COMPOSE


def _read_hardening_overlay(compose_path: Path) -> tuple[dict[str, Any], str | None]:
    """Read a compose file as a hardening overlay of one ``main`` service.

    Returns:
        The service's keys and ``None``, or an empty dict and the refusal
        when the file is anything more than such an overlay.
    """
    try:
        # A repeated mapping key is refused: the later value would replace
        # the earlier one, which could be the restriction.
        data: Any = yaml.load(  # noqa: S506 - a SafeLoader subclass
            compose_path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader
        )
    except Exception:  # noqa: BLE001
        # Whatever a malformed file makes the parser raise, it is a refusal.
        return {}, REFUSAL_VERIFIER_COMPOSE
    if not isinstance(data, dict):
        return {}, REFUSAL_VERIFIER_COMPOSE
    document: dict[Any, Any] = data
    services: Any = document.get("services")
    if not isinstance(services, dict):
        return {}, REFUSAL_VERIFIER_COMPOSE
    service_map: dict[Any, Any] = services
    if len(service_map) > 1:
        return {}, REFUSAL_VERIFIER_MULTI_SERVICE
    body: Any = service_map.get(MAIN_SERVICE_NAME, False)
    if body is None:
        body = {}
    if set(document) - {"services", "version"} or not isinstance(body, dict):
        return {}, REFUSAL_VERIFIER_COMPOSE
    if not isinstance(document.get("version", ""), str):
        return {}, REFUSAL_VERIFIER_COMPOSE
    overlay: dict[Any, Any] = body
    if not all(_is_hardening_key(key, value) for key, value in overlay.items()):
        return {}, REFUSAL_VERIFIER_COMPOSE
    return dict(overlay), None


def _is_hardening_key(key: Any, value: Any) -> bool:
    """Whether a compose service key only restricts the container.

    ``init: false`` would turn off the init process the service gets by
    default. A ``pids_limit`` of ``-1`` or ``0`` means no limit, and so does
    one above the kernel's largest process count.
    """
    if key == "network_mode":
        return value == "none"
    if key == "init":
        return value is True
    if key == "pids_limit":
        return (
            isinstance(value, int)
            and not isinstance(value, bool)
            and 0 < value <= _MAX_PIDS_LIMIT
        )
    if key in ("cap_drop", "security_opt"):
        if not isinstance(value, list):
            return False
        items: list[Any] = value
        if not all(isinstance(item, str) for item in items):
            return False
        return key == "cap_drop" or all(item in _NO_NEW_PRIVILEGES for item in items)
    return False


def _unsettable_env_names(env: dict[str, str]) -> list[str]:
    """Names of the ``env`` entries a container cannot be given as written.

    Only values that may be set on the container are looked at: a value read
    from the host goes to the test script instead. When the entries are too
    large together, all of them are named. Names are cut to 80 characters.
    """
    literal = literal_env_values(env)
    sizes = {
        name: len(f"{name}={value}".encode("utf-8", "surrogateescape"))
        for name, value in literal.items()
    }
    if sum(sizes.values()) >= _MAX_ENV_BYTES:
        return sorted(name[:80] for name in literal)
    bad: list[str] = []
    for name, value in literal.items():
        if (
            not name
            or "=" in name
            or name != name.rstrip()
            or "\0" in name
            or "\0" in value
            or _yaml_cannot_load(name)
            or _yaml_cannot_load(value)
            or sizes[name] >= _MAX_ENV_ENTRY_BYTES
        ):
            bad.append(name[:80])
    return sorted(bad)


def _yaml_cannot_load(text: str) -> bool:
    """Whether ``text``, written in a YAML file without quotes, fails to load.

    A compose file may hold a name or value unquoted, and it is read with
    PyYAML, which takes some text for a typed value and then cannot build
    it: ``=``, ``<<``, a date such as ``0000-00-00``, a number such as
    ``0x_``.
    """
    tag = _YAML_RESOLVER.resolve(yaml.ScalarNode, text, (True, False))
    if tag == "tag:yaml.org,2002:str":
        return False
    try:
        yaml.constructor.SafeConstructor().construct_object(
            yaml.ScalarNode(tag, text), deep=True
        )
    except Exception:
        return True
    return False


def _resolve_network_policy(
    config: TaskConfig, env_config: EnvironmentConfig
) -> tuple[NetworkMode, list[str]]:
    """The verifier's policy while it verifies: phase override, else baseline.

    The choice follows the verifier phase of Harbor's
    ``resolve_trial_network_plan`` for a run with no extra allowed hosts.
    """
    verifier = config.verifier
    if verifier.network_mode is not None:
        mode, hosts = verifier.network_mode, verifier.allowed_hosts
    else:
        mode, hosts = env_config.network_mode, env_config.allowed_hosts
    # An entry that is blank once normalised names no host.
    normalised = (_normalise_host(host) for host in hosts or [])
    return mode, [host for host in normalised if host]


def _normalise_host(host: str) -> str:
    """Write an allowed host the way Harbor's task config normalises it.

    An entry that is not a valid address or range is returned lower-cased
    and trimmed: host entries are not validated here.
    """
    host = host.strip().lower().rstrip(".")
    if "%" in host:
        return host
    try:
        if "/" in host:
            return ip_network(host, strict=True).compressed
        if ":" in host:
            return ip_address(host).compressed
    except ValueError:
        pass
    return host


def _plan_artifacts(entries: list[ArtifactConfig]) -> list[PlannedArtifact]:
    """Prepend the conventional artifacts directory and mark entries to skip.

    Only an entry that is kept makes a claim, so a skipped entry never causes
    a later one to be skipped. The order of the entries is kept.
    """
    convention = str(EnvironmentPaths().artifacts_dir)
    # Declared fields only: a key the task adds to an entry is not copied, so
    # it can never be read as a field of the plan such as ``skip_reason``.
    declared = set(ArtifactConfig.model_fields)
    planned = [
        PlannedArtifact.model_validate(
            {**e.model_dump(include=declared), "source": _normalise_source(e.source)}
        )
        for e in entries
    ]
    # The task's own entry replaces the conventional one only when it names
    # the directory as written (trailing slashes aside).
    if not any(
        e.source.rstrip("/") == convention and _is_main_service(e) for e in entries
    ):
        planned.insert(0, PlannedArtifact(source=convention))

    claims: list[PurePosixPath] = []
    for artifact in planned:
        absolute = artifact.source.startswith("/")
        claim = PurePosixPath(artifact.destination or artifact.source.lstrip("/"))
        artifact.skip_reason = _skip_reason(
            PurePosixPath(artifact.source) if absolute else None, claim, claims
        )
        if artifact.skip_reason is None:
            claims.append(claim)
    return planned


def _skip_reason(
    source: PurePosixPath | None,
    claim: PurePosixPath,
    claims: list[PurePosixPath],
) -> str | None:
    """Why an artifact is not transferred; ``source`` is ``None`` when relative."""
    paths = EnvironmentPaths()
    if source is not None:
        if source == PurePosixPath("/"):
            return SKIP_IS_ROOT
        if _paths_overlap(source, paths.tests_dir):
            return SKIP_OVERLAPS_TESTS
        if _paths_overlap(source, paths.verifier_dir):
            return SKIP_OVERLAPS_VERIFIER_LOGS
    if any(_paths_overlap(claim, earlier) for earlier in claims):
        return SKIP_CLAIM_CONFLICT
    return None


def path_is_at_or_inside(path: str, source: str) -> bool:
    """Whether ``path`` is the artifact source ``source`` or lies inside it.

    Repeated slashes, ``.`` parts and a trailing slash are passed over. A
    path with a ``..`` part is compared as written only: where it leads
    depends on the symbolic links before it, which are not known here.
    """
    place = PurePosixPath(source)
    written = PurePosixPath(path)
    if place == written or place in written.parents:
        return True
    parts = path.split("/")
    if not path.startswith("/") or ".." in parts:
        return False
    here = PurePosixPath("/" + "/".join(part for part in parts if part))
    return place == here or place in here.parents


def _normalise_source(source: str) -> str:
    """Give an absolute source one leading slash and no trailing one.

    POSIX keeps a leading ``//`` as its own root, so ``//tests`` would
    otherwise never compare equal to ``/tests``.
    """
    if not source.startswith("/"):
        return source
    return str(PurePosixPath("/" + source.lstrip("/")))


def _is_main_service(artifact: ArtifactConfig) -> bool:
    return artifact.service in (None, MAIN_SERVICE_NAME)


def _paths_overlap(a: PurePosixPath, b: PurePosixPath) -> bool:
    """Whether two container paths are equal or one contains the other."""
    return a == b or a in b.parents or b in a.parents

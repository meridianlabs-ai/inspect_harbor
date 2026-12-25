"""Inspect AI Task interface to Harbor tasks"""

import hashlib
import logging
from collections import Counter
from pathlib import Path, PurePosixPath

from inspect_ai import Task, task
from inspect_ai._util._async import run_coroutine

from inspect_harbor._harbor.compose_policy import parse_compose_allow
from inspect_harbor._harbor.converters import harbor_task_to_sample
from inspect_harbor._harbor.git_tasks import GitTaskSpec, download_git_tasks
from inspect_harbor._harbor.hub import (
    HubClient,
    HubTaskRef,
    download_hub_tasks,
    resolve_hub_dataset,
)
from inspect_harbor._harbor.local import filter_entries, list_local_dataset_tasks
from inspect_harbor._harbor.models import NetworkMode
from inspect_harbor._harbor.registry import resolve_registry_dataset
from inspect_harbor._harbor.sandbox_utils import host_env_names, parse_host_env_allow
from inspect_harbor._harbor.scorer import harbor_scorer
from inspect_harbor._harbor.setup import (
    ENVIRONMENT_SERVICES_METADATA_KEY,
    harbor_setup,
)
from inspect_harbor._harbor.solver import default_agent
from inspect_harbor._harbor.task_dir import HarborTask

logger = logging.getLogger(__name__)


class UnsupportedTaskFeatureError(NotImplementedError):
    """Tasks use Harbor features that inspect_harbor does not run.

    Attributes:
        reasons: One entry per feature, each naming the tasks that use it.
    """

    def __init__(self, reasons: list[str]) -> None:
        """Build the message from ``reasons``."""
        self.reasons = list(reasons)
        super().__init__(
            "Harbor task features not yet supported by inspect_harbor:\n  - "
            + "\n  - ".join(self.reasons)
        )


@task
def harbor(
    path: str | Path | None = None,
    task_git_url: str | None = None,
    task_git_commit_id: str | None = None,
    registry_url: str | None = None,
    registry_path: str | Path | None = None,
    dataset_name_version: str | None = None,
    package_name: str | None = None,
    package_ref: str = "latest",
    dataset_task_names: str | list[str] | None = None,
    dataset_exclude_task_names: str | list[str] | None = None,
    n_tasks: int | None = None,
    disable_verification: bool = False,
    overwrite_cache: bool = False,
    sandbox_env_name: str = "docker",
    override_cpus: int | None = None,
    override_memory_mb: int | None = None,
    override_gpus: int | None = None,
    compose_allow: str | list[str] | None = None,
    host_env_allow: str | list[str] | None = None,
) -> Task:
    """Harbor task loader for Inspect AI.

    Args:
        path: For local tasks/datasets: absolute path to task or dataset directory.
              For git tasks: task identifier within the repository (e.g. ``aime_i-9``).
        task_git_url: Git URL for downloading a task from a remote repository.
        task_git_commit_id: Git commit ID to pin the task version (requires task_git_url).
        registry_url: Registry URL for remote datasets.
        registry_path: Path to local registry for datasets.
        dataset_name_version: Dataset ``name@version`` (e.g. ``dataset@1.0``).
        package_name: Slug of a hub-published dataset in ``org/name`` form (e.g. ``harbor/hello-world``).
        package_ref: Harbor ref to pin to (digest, revision number, tag, or ``latest``). Defaults to ``latest``.
        dataset_task_names: Task names to include from dataset (glob patterns; a single pattern or a list).
        dataset_exclude_task_names: Task names to exclude from dataset (glob patterns; a single pattern or a list).
        n_tasks: Maximum number of tasks to include (applied after task_names/exclude_task_names filtering).
        disable_verification: Disable task verification. Verification checks whether task files exist.
        overwrite_cache: Force re-download and overwrite cached tasks (default: False).
        sandbox_env_name: Sandbox environment name (default: ``docker``).
        override_cpus: Override the number of CPUs for the environment.
        override_memory_mb: Override the memory (in MB) for the environment.
        override_gpus: Override the number of GPUs for the environment.
        compose_allow: What a task's ``docker-compose.yaml`` may ask of the machine
            that runs it, beyond the default: one or more of ``privileged``,
            ``docker-socket``, ``devices``, ``capabilities``, ``security-opt``,
            ``runtime``, ``host-namespaces``, ``host-binds``, ``external-resources``
            and ``image-tags`` (a comma-separated string or a list), or ``all`` for
            every one of them. A task that asks for more than is allowed fails to
            load, and the error names what to add.
        host_env_allow: The host environment variables a task may read, by name
            (a comma-separated string or a list). A task reads one with ``${VAR}``
            in ``[environment].env``, ``[verifier].env`` or ``[solution].env`` of
            its ``task.toml``, or in its ``docker-compose.yaml``. A reference to a
            variable that is not named here becomes its ``:-default`` when it has
            one; any other reference to one stops the task, and the error names
            what to add.

    Returns:
        Task: Configured Inspect AI task
    """
    allowed = parse_compose_allow(compose_allow)
    host_env_allowed = parse_host_env_allow(host_env_allow)
    host_env_withheld: set[str] = set()
    harbor_task_objects = load_harbor_tasks(
        path=path,
        task_git_url=task_git_url,
        task_git_commit_id=task_git_commit_id,
        registry_url=registry_url,
        registry_path=registry_path,
        dataset_name_version=dataset_name_version,
        package_name=package_name,
        package_ref=package_ref,
        dataset_task_names=dataset_task_names,
        dataset_exclude_task_names=dataset_exclude_task_names,
        n_tasks=n_tasks,
        disable_verification=disable_verification,
        overwrite_cache=overwrite_cache,
    )

    sample_ids = _disambiguate_sample_ids(harbor_task_objects)
    samples = [
        harbor_task_to_sample(
            ht,
            sandbox_env_name=sandbox_env_name,
            override_cpus=override_cpus,
            override_memory_mb=override_memory_mb,
            override_gpus=override_gpus,
            compose_allow=allowed,
            sample_id=sid,
            host_env_allow=host_env_allowed,
            host_env_withheld=host_env_withheld,
        )
        for ht, sid in zip(harbor_task_objects, sample_ids, strict=True)
    ]
    if host_env_withheld:
        logger.warning(
            "Set in the host environment and not named in host_env_allow: %s. "
            "A task that asks for one of these with a `:-default` gets the "
            "default.",
            host_env_names(host_env_withheld),
        )

    # We run a task on Modal as a single sandbox, so only one compose service
    # would start. Running without the other services would produce
    # misleading scores. The services are those of the converted environment,
    # so the refusal and the conversion cannot disagree about a compose file.
    if sandbox_env_name == "modal":
        multi_service = [
            ht.name
            for ht, sample in zip(harbor_task_objects, samples, strict=True)
            if ENVIRONMENT_SERVICES_METADATA_KEY in (sample.metadata or {})
        ]
        if multi_service:
            raise NotImplementedError(
                "Harbor task features not yet supported by inspect_harbor:\n  - "
                "Tasks with more than one compose service are not supported on "
                f"Modal (`environment/docker-compose.yaml`): {multi_service}"
            )

    # The setup solver is only attached when a sample needs it, so the plan
    # of every other task is unchanged.
    needs_setup = any(
        ENVIRONMENT_SERVICES_METADATA_KEY in (s.metadata or {}) for s in samples
    )

    return Task(
        dataset=samples,
        setup=harbor_setup() if needs_setup else None,
        solver=default_agent(),
        scorer=harbor_scorer(),
    )


def load_harbor_tasks(
    path: str | Path | None = None,
    task_git_url: str | None = None,
    task_git_commit_id: str | None = None,
    registry_url: str | None = None,
    registry_path: str | Path | None = None,
    dataset_name_version: str | None = None,
    package_name: str | None = None,
    package_ref: str = "latest",
    dataset_task_names: str | list[str] | None = None,
    dataset_exclude_task_names: str | list[str] | None = None,
    n_tasks: int | None = None,
    disable_verification: bool = False,
    overwrite_cache: bool = False,
) -> list[HarborTask]:
    """Load Harbor tasks from various sources.

    Args:
        path: For local tasks/datasets: absolute path to task or dataset directory.
              For git tasks: task identifier within the repository (e.g. ``aime_i-9``).
        task_git_url: Git URL for downloading a task from a remote repository.
        task_git_commit_id: Git commit ID to pin the task version (requires task_git_url).
        registry_url: Registry URL for remote datasets.
        registry_path: Path to local registry for datasets.
        dataset_name_version: Dataset ``name@version`` (e.g. ``dataset@1.0``).
        package_name: Slug of a hub-published dataset in ``org/name`` form (e.g. ``harbor/hello-world``).
        package_ref: Harbor ref to pin to (digest, revision number, tag, or ``latest``). Defaults to ``latest``.
        dataset_task_names: Task names to include from dataset (glob patterns; a single pattern or a list).
        dataset_exclude_task_names: Task names to exclude from dataset (glob patterns; a single pattern or a list).
        n_tasks: Maximum number of tasks to include (applied after task_names/exclude_task_names filtering).
        disable_verification: Disable task verification. Verification checks whether task files exist.
        overwrite_cache: Force re-download and overwrite cached tasks.

    Returns:
        list[HarborTask]: List of loaded Harbor task objects.
    """
    path, registry_path = _normalize_paths(path, registry_path)
    # ``inspect eval -T dataset_task_names=foo`` arrives as a bare string.
    dataset_task_names = _as_list(dataset_task_names)
    dataset_exclude_task_names = _as_list(dataset_exclude_task_names)

    task_specified: bool = task_git_url is not None or task_git_commit_id is not None
    registry_specified: bool = (
        dataset_name_version is not None
        or registry_url is not None
        or registry_path is not None
    )
    package_specified: bool = package_name is not None
    # Filters apply to any dataset source (local dir, registry, or package).
    filters_specified: bool = (
        dataset_task_names is not None
        or dataset_exclude_task_names is not None
        or n_tasks is not None
    )

    sources = sum([task_specified, registry_specified, package_specified])
    if sources > 1:
        raise ValueError(
            "Cannot mix task, dataset, and package parameters. "
            f"Task params: git_url={task_git_url}, commit={task_git_commit_id}. "
            f"Dataset params: name_version={dataset_name_version}, registry_url={registry_url}. "
            f"Package params: package_name={package_name}, package_ref={package_ref}."
        )
    if path is not None and (registry_specified or package_specified):
        raise ValueError(
            "Cannot set both 'path' and a dataset source (dataset_name_version, "
            "registry_url, registry_path, or package_name)."
        )
    if task_specified and filters_specified:
        raise ValueError(
            "dataset_task_names, dataset_exclude_task_names, and n_tasks do not "
            "apply to a single git task"
        )
    if (
        filters_specified
        and path is None
        and not registry_specified
        and not package_specified
    ):
        raise ValueError(
            "Cannot specify dataset_task_names, dataset_exclude_task_names, or "
            "n_tasks without also specifying path, dataset_name_version, or package_name"
        )

    if path is not None:
        if task_git_url:
            task_paths = _load_git_task(
                path, task_git_url, task_git_commit_id, overwrite_cache
            )
        else:
            task_paths = _load_local_path(
                path,
                dataset_task_names,
                dataset_exclude_task_names,
                n_tasks,
                disable_verification,
            )
        return _build_harbor_tasks(task_paths, disable_verification)

    if task_specified:
        raise ValueError("Task configuration with task_git_url requires path parameter")

    if registry_specified:
        if dataset_name_version is None:
            raise ValueError(
                "Cannot specify registry_url, registry_path, dataset_task_names, or "
                "dataset_exclude_task_names without also specifying dataset_name_version or path"
            )

        task_paths = _load_from_registry(
            dataset_name_version,
            registry_url,
            registry_path,
            dataset_task_names,
            dataset_exclude_task_names,
            n_tasks,
            overwrite_cache,
        )
        return _build_harbor_tasks(task_paths, disable_verification)

    if package_name is not None:
        task_paths = _load_from_package(
            package_name,
            package_ref,
            dataset_task_names,
            dataset_exclude_task_names,
            n_tasks,
            overwrite_cache,
        )
        return _build_harbor_tasks(task_paths, disable_verification)

    raise ValueError(
        "Must specify either path, task parameters, dataset parameters, or package parameters"
    )


def _disambiguate_sample_ids(harbor_tasks: list[HarborTask]) -> list[str]:
    """Return a unique ``Sample.id`` for each task."""
    name_counts = Counter(t.name for t in harbor_tasks)
    return [
        t.name
        if name_counts[t.name] == 1
        else f"{t.name}@{hashlib.sha256(str(t.task_dir).encode()).hexdigest()[:8]}"
        for t in harbor_tasks
    ]


def _build_harbor_tasks(
    task_paths: list[Path], disable_verification: bool
) -> list[HarborTask]:
    """Construct ``HarborTask`` objects, validating unsupported task shapes."""
    harbor_tasks = [
        HarborTask(task_dir=p, disable_verification=disable_verification)
        for p in task_paths
    ]

    multi_step: list[str] = []
    windows: list[str] = []
    prior_context: list[str] = []
    mcp_servers: list[str] = []
    skills_dir: list[str] = []
    allowlist: list[str] = []
    phase_network: list[str] = []

    for t in harbor_tasks:
        if t.has_steps:
            multi_step.append(t.name)
        # Harbor 0.22+ tasks can ship prior agent context as an ATIF
        # trajectory.json beside instruction.md; Harbor seeds the agent's
        # session with it before the run (and fails fast when the agent
        # can't load it). We can't seed the react agent's session, and
        # running without the context the instruction assumes would
        # produce misleading scores.
        if (t.task_dir / "trajectory.json").exists():
            prior_context.append(t.name)
        env = t.config.environment
        if str(getattr(env.os, "value", env.os)).lower() == "windows":
            windows.append(t.name)
        if env.mcp_servers:
            mcp_servers.append(t.name)
        if env.skills_dir is not None:
            skills_dir.append(t.name)
        # We can't enforce an egress allowlist, so flag it as degraded below.
        # Harbor enforces it with a transparent-proxy sidecar (nftables,
        # NET_ADMIN, per-phase policy switching) we don't reproduce, and
        # inspect_ai has no egress-allowlist primitive, only network_mode
        # none/bridge/host. See
        # https://github.com/meridianlabs-ai/inspect_harbor/issues/118.
        if env.network_mode == NetworkMode.ALLOWLIST:
            allowlist.append(t.name)
        # Harbor switches the egress policy between the agent and verifier
        # phases; inspect_ai has no way to change a sandbox's networking
        # after it is up, so each service keeps the networking it started
        # with throughout.
        if any(
            phase.network_mode is not None and phase.network_mode != env.network_mode
            for phase in (t.config.agent, t.config.verifier)
        ):
            phase_network.append(t.name)

    blocking: list[str] = []
    if multi_step:
        blocking.append(f"Multi-step tasks: {multi_step}")
    if windows:
        blocking.append(
            f"Windows containers (`[environment].os = 'windows'`): {windows}"
        )
    if prior_context:
        blocking.append(
            f"Prior-context tasks (trajectory.json beside instruction.md): {prior_context}"
        )
    if blocking:
        raise UnsupportedTaskFeatureError(blocking)

    degraded: list[str] = []
    if mcp_servers:
        degraded.append(f"`[environment].mcp_servers`: {mcp_servers}")
    if skills_dir:
        degraded.append(f"`[environment].skills_dir`: {skills_dir}")
    if allowlist:
        degraded.append(
            "`[environment].network_mode = 'allowlist'` (egress allowlist cannot "
            f"be enforced in a plain compose project; treated as 'public'): {allowlist}"
        )
    if phase_network:
        degraded.append(
            "`[agent].network_mode`/`[verifier].network_mode` (per-phase network "
            "policies cannot be applied to a running sandbox; each service "
            "keeps the networking it started with through both phases): "
            f"{phase_network}"
        )
    if degraded:
        logger.warning(
            "task.toml fields declared but not wired up by inspect_harbor (task will "
            "run with degraded fidelity):\n  - %s",
            "\n  - ".join(degraded),
        )

    return harbor_tasks


def _normalize_paths(*paths: str | Path | None) -> tuple[Path | None, ...]:
    """Normalize string paths to Path objects."""
    return tuple(Path(p) if p is not None else None for p in paths)


def _as_list(value: str | list[str] | None) -> list[str] | None:
    """Accept a single pattern where a list of patterns is expected."""
    return [value] if isinstance(value, str) else value


def _load_git_task(
    path: Path,
    task_git_url: str,
    task_git_commit_id: str | None,
    overwrite_cache: bool,
) -> list[Path]:
    """Load a task from a git repository."""
    spec = GitTaskSpec(
        git_url=task_git_url,
        path=PurePosixPath(path.as_posix()),
        git_commit_id=task_git_commit_id,
    )
    return run_coroutine(download_git_tasks([spec], overwrite=overwrite_cache))


def _load_local_path(
    path: Path,
    dataset_task_names: list[str] | None,
    dataset_exclude_task_names: list[str] | None,
    n_tasks: int | None,
    disable_verification: bool,
) -> list[Path]:
    """Load from a local path - either a single task or a dataset directory."""
    if HarborTask.is_valid_dir(path, disable_verification=disable_verification):
        return [path]
    if (path / "task.toml").exists():
        # It is meant to be a task, so surface the real error rather than
        # scanning its subdirectories as if it were a dataset.
        HarborTask(path, disable_verification=disable_verification)
    return list_local_dataset_tasks(
        path,
        dataset_task_names,
        dataset_exclude_task_names,
        n_tasks,
        disable_verification,
    )


def _load_from_registry(
    dataset_name_version: str,
    registry_url: str | None,
    registry_path: Path | None,
    dataset_task_names: list[str] | None,
    dataset_exclude_task_names: list[str] | None,
    n_tasks: int | None,
    overwrite_cache: bool,
) -> list[Path]:
    """Load tasks from a ``name@version`` dataset in a JSON registry file."""

    async def _resolve_and_download() -> list[Path]:
        entries = await resolve_registry_dataset(
            dataset_name_version, url=registry_url, path=registry_path
        )
        if not entries:
            raise ValueError(f"Dataset {dataset_name_version!r} has no tasks")
        entries = filter_entries(
            entries,
            lambda e: e.name,
            dataset_task_names,
            dataset_exclude_task_names,
            n_tasks,
        )
        git_specs = [e for e in entries if isinstance(e, GitTaskSpec)]
        git_paths = iter(await download_git_tasks(git_specs, overwrite=overwrite_cache))
        return [next(git_paths) if isinstance(e, GitTaskSpec) else e for e in entries]

    return run_coroutine(_resolve_and_download())


def _load_from_package(
    package_name: str,
    package_ref: str,
    dataset_task_names: list[str] | None,
    dataset_exclude_task_names: list[str] | None,
    n_tasks: int | None,
    overwrite_cache: bool,
) -> list[Path]:
    """Load tasks from an ``org/name@ref`` dataset on the Harbor hub."""

    async def _resolve_and_download() -> list[Path]:
        slug = f"{package_name}@{package_ref}"
        client = HubClient()
        try:
            metadata = await resolve_hub_dataset(slug, client=client)
            if not metadata.task_refs:
                raise ValueError(f"Dataset {slug!r} has no tasks")
            refs: list[HubTaskRef] = filter_entries(
                metadata.task_refs,
                lambda t: t.slug,
                dataset_task_names,
                dataset_exclude_task_names,
                n_tasks,
            )
            paths = await download_hub_tasks(
                refs, overwrite=overwrite_cache, client=client
            )
            # Like Harbor, count the dataset download for its authors.
            await client.record_dataset_download(metadata.dataset_version_id)
            return paths
        finally:
            await client.aclose()

    return run_coroutine(_resolve_and_download())

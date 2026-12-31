"""Start a second Inspect sandbox for a separate-mode verifier.

A sample's sandboxes are started before the solver runs. A separate-mode
verifier needs one more while the sample is being scored: a fresh environment,
on the same provider as the agent's, that exists only while the test script
runs. ``verifier_sandbox`` starts it by calling the provider's own
``sample_init`` and ``sample_cleanup``.

Design notes:

* **The Inspect internals for starting a sandbox are used in this module**:
  the sandbox provider registry and the providers' lifecycle class methods,
  the event-recording wrapper around a sandbox, and the active sample (its
  task name and run). ``check_inspect_internals`` is called at load and
  reports the ones it finds missing.
* **The provider is the live one.** The verifier starts on the provider the
  sample's own sandbox is running on, whatever the task was loaded for
  (``sandbox_utils.live_provider_name``), and only on a provider in
  ``SUPPORTED_PROVIDERS``. When the provider cannot be told, the verifier is
  refused: before the agent runs (``check_sample_provider`` is a setup
  step) and again at scoring. There is no fallback to the agent's sandbox.
* **Docker images are built once.** Docker's ``task_init`` builds the
  image. It runs once per image and run, under a lock, so concurrent
  samples wait for one build. Inside an eval it adds to the run's record of
  Docker resources and does not reset it. Other providers get no
  ``task_init`` here: theirs replaces the record of running sandboxes that
  the end-of-run clean-up relies on, and they build in ``sample_init``.
* **A build that fails twice is not tried again.** The cause of a
  failed Docker build is not known here, so one failure may be passing (a
  registry limit, a busy daemon): the next sample that needs the image builds it
  again. After a second failure the error is remembered and given to every
  later sample of the run that uses the image. A build that timed out or was
  cancelled is never counted: another task may share the image and allow
  more time.
* **What is built is what was loaded.** The image tag is a hash of the build
  directory taken at load. The directory is hashed again just before it is
  used, and a different hash is an error.
* **The start-up limit is ``[environment].build_timeout_sec``**, covering
  the build and the start of the environment for the sample that builds.
  Waiting for another sample's build is not counted, and the start gets at
  least one second however long the build took.
* **Verifiers have their own concurrency limit** (``MAX_VERIFIERS`` per
  provider) rather than a ``max_sandboxes`` slot: a sample holds its sandbox
  slot while it is scored, so taking a second one could deadlock.
* **Clean-up is shielded from cancellation** and bounded. A verifier that is
  still left (a start-up that timed out or was cancelled) was registered with
  the provider by ``sample_init`` like any sample sandbox, so Inspect's
  end-of-run clean-up removes it.
"""

import logging
import time
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple, cast

import anyio
import anyio.lowlevel
import anyio.to_thread
from inspect_ai._display import display
from inspect_ai.util import ComposeConfig, SandboxEnvironment, concurrency, sandbox

from inspect_harbor._harbor.converters import image_tag as content_image_tag
from inspect_harbor._harbor.sandbox_utils import (
    active_run_id,
    live_provider_name,
    sample_sandbox_count,
    unwrap_sandbox,
)
from inspect_harbor._harbor.verifier_plan import VerifierPlan

logger = logging.getLogger(__name__)

TESTED_INSPECT_VERSION = "0.3.298"
"""The inspect-ai release this module's use of internals was checked against."""

MAX_VERIFIERS = 8
"""Separate verifiers that may be in use for scoring at once, per provider."""

_CLEANUP_TIMEOUT_SEC = 60


class VerifierStartupError(RuntimeError):
    """The verifier's sandbox could not be built or started."""


class VerifierStartupTimeoutError(VerifierStartupError, TimeoutError):
    """Building and starting the verifier's sandbox took longer than allowed."""


class UnsupportedProviderError(NotImplementedError):
    """Separate verifiers are not supported on the sandbox provider in use."""


class InspectInternalsError(RuntimeError):
    """The installed inspect-ai lacks an internal this module depends on."""


@dataclass(frozen=True)
class ProviderPolicy:
    """How a sandbox provider is driven for a verifier.

    Attributes:
        task_init: Call the provider's ``task_init`` (once per image) before
            ``sample_init``, and remember a build that keeps failing.
        compose_interpolation: The provider hands the compose config to
            Docker Compose, which replaces ``$`` references in its values
            from the host environment. Every ``$`` in the verifier's config
            is then escaped, so that a value reaches the container as the
            task wrote it and nothing is read from the host.
        multi_service_agent: The provider can be told from a running sample
            (see ``live_provider_name``) when the agent's environment has
            more than one service. Where it cannot, such a task is refused
            at load.
        container_hardening: The provider applies the container hardening
            keys of the verifier's compose service (``HARDENING_KEYS``).
            Where it does not, loading warns for a verifier that has any.
    """

    task_init: bool
    compose_interpolation: bool
    multi_service_agent: bool
    container_hardening: bool


HARDENING_KEYS = ("pids_limit", "cap_drop", "security_opt")
"""Compose service keys that harden a verifier's container."""

SUPPORTED_PROVIDERS: dict[str, ProviderPolicy] = {
    "docker": ProviderPolicy(
        task_init=True,
        compose_interpolation=True,
        multi_service_agent=True,
        container_hardening=True,
    ),
    "modal": ProviderPolicy(
        task_init=False,
        compose_interpolation=False,
        multi_service_agent=True,
        container_hardening=False,
    ),
    # Daytona's per-service class for a multi-service environment has no
    # registered name and stores no connection.
    "daytona": ProviderPolicy(
        task_init=False,
        compose_interpolation=False,
        multi_service_agent=False,
        container_hardening=False,
    ),
}
"""Providers a separate verifier can run on."""


class _Internals(NamedTuple):
    registry_find_sandboxenv: Any
    proxy_type: Any
    sample_active: Any


# A build key is (event loop, run id, provider, image), so a later run in the
# same process starts clean and a lock is never used from another loop.
_BuildKey = tuple[object, str | None, str, str]
_build_locks: dict[_BuildKey, anyio.Lock] = {}
_built: set[_BuildKey] = set()
_build_failures: dict[_BuildKey, int] = {}
_failed_builds: dict[_BuildKey, str] = {}
# The display's suspension that the builds under way share, and their count.
_suspension: AbstractContextManager[None] | None = None
_suspended_builds = 0
# Failed builds of one image before the failure is remembered for the run.
_BUILD_ATTEMPTS = 2


def check_inspect_internals() -> None:
    """Check that the installed inspect-ai has the internals used here.

    Raises:
        InspectInternalsError: Naming what is missing.
    """
    internals = _internals()
    missing = [
        name
        for owner, name in (
            (internals.proxy_type, "no_events"),
            (SandboxEnvironment, "sample_init"),
            (SandboxEnvironment, "sample_cleanup"),
            (SandboxEnvironment, "task_init"),
            (SandboxEnvironment, "as_type"),
        )
        if not hasattr(owner, name)
    ]
    if missing:
        raise InspectInternalsError(_internals_message(", ".join(missing)))


_hardening_warned: dict[str, str] = {}
# Task to the provider its latest load warned about, for tasks it warned about.


def provider_policy(provider: str) -> ProviderPolicy:
    """The policy for ``provider``.

    Raises:
        UnsupportedProviderError: When separate verifiers do not run on it.
    """
    policy = SUPPORTED_PROVIDERS.get(provider)
    if policy is None:
        raise UnsupportedProviderError(
            f"Separate-mode verifiers are not supported yet on the {provider!r} "
            f"sandbox provider (supported: {', '.join(SUPPORTED_PROVIDERS)})."
        )
    return policy


def unapplied_hardening(plan: VerifierPlan, provider: str) -> list[str]:
    """The container hardening keys of ``plan`` that ``provider`` does not apply.

    Empty for a provider that applies them, and for one that separate
    verifiers do not run on.
    """
    policy = SUPPORTED_PROVIDERS.get(provider)
    if policy is None or policy.container_hardening:
        return []
    service = plan.compose.get("services", {}).get("default", {})
    return [key for key in HARDENING_KEYS if service.get(key)]


REFUSAL_NO_CHOWN = (
    "the verifier's compose file drops the CHOWN capability (`cap_drop`) and "
    "`[verifier].user` is not root, so artifacts cannot be given to that user"
)


REFUSAL_NO_CHOWN_IMAGE_USER = (
    "the verifier's compose file drops the CHOWN capability (`cap_drop`) and "
    "the default user of the verifier's image is not root, so artifacts "
    "cannot be given to that user"
)


def chown_refusal(plan: VerifierPlan, provider: str) -> str | None:
    """Why ``plan`` cannot be run on ``provider`` for want of ``chown``.

    Restored artifacts are given to ``[verifier].user`` by root, which needs
    the CHOWN capability. ``None`` when the user is root or not set, when the
    capability is kept, and on a provider that does not apply ``cap_drop``.
    """
    if plan.user is None or plan.user.split(":", 1)[0] in ("root", "0"):
        return None
    return REFUSAL_NO_CHOWN if _drops_chown(plan, provider) else None


def image_user_chown_refusal(
    plan: VerifierPlan, provider: str, owner: str | None
) -> str | None:
    """The same, for an owner that comes from the verifier's image.

    Without ``[verifier].user`` the artifacts are given to the image's
    default user when that is not root. Who that is is known only once the
    verifier's sandbox runs, so this is asked then and not at load.

    Args:
        plan: The verifier plan.
        provider: The provider the verifier runs on.
        owner: ``VerifierUsers.owner`` for the running sandbox.
    """
    if plan.user is not None or owner is None:
        return None
    return REFUSAL_NO_CHOWN_IMAGE_USER if _drops_chown(plan, provider) else None


def check_scoring_within_sample() -> None:
    """Refuse to start a verifier for scoring that runs outside its sample.

    A verifier's sandbox is started, tracked and removed through what the
    provider set up for the running sample. Scoring a running sample from
    outside it (``inspect ctl sample score``, ``inspect ctl task score``)
    has none of that, so a sandbox started there could be left running.

    Raises:
        VerifierStartupError: When no sample is active.
    """
    if _internals().sample_active() is None:
        raise VerifierStartupError(
            "A separate verifier is started only by its own running sample. "
            "Scoring a running sample from outside it (`inspect ctl sample "
            "score`, `inspect ctl task score`) is not supported for a task "
            "with a separate verifier; it is graded when the sample is "
            "scored at its end."
        )


def _drops_chown(plan: VerifierPlan, provider: str) -> bool:
    """Whether the verifier's root runs without the CHOWN capability on ``provider``."""
    policy = SUPPORTED_PROVIDERS.get(provider)
    if policy is None or not policy.container_hardening:
        return False
    dropped = plan.compose.get("services", {}).get("default", {}).get("cap_drop")
    names = {str(name).upper().removeprefix("CAP_") for name in dropped or []}
    return bool(names & {"ALL", "CHOWN"})


def hardening_warning(provider: str, tasks: list[str]) -> str:
    """The warning for verifiers that run without their container hardening.

    Args:
        provider: The provider that does not apply the settings.
        tasks: One entry per task: its name and the settings, as
            ``name (pids_limit, cap_drop)``.
    """
    return (
        f"The {provider!r} sandbox provider does not apply these container "
        "settings of a separate verifier; it runs without them:\n  - "
        + "\n  - ".join(tasks)
    )


def note_hardening_warned(
    provider: str, loaded: Iterable[str], warned: Iterable[str]
) -> None:
    """Record which of the tasks just loaded the load-time warning named.

    Args:
        provider: The provider the tasks were loaded for.
        loaded: Every separate-mode task of the load; what an earlier load
            recorded for one of them is forgotten.
        warned: Those the warning named.
    """
    for task in loaded:
        _hardening_warned.pop(task, None)
    for task in warned:
        _hardening_warned[task] = provider


def hardening_warned(provider: str, task: str) -> bool:
    """Whether the latest load of ``task`` warned about it on ``provider``."""
    return _hardening_warned.get(task) == provider


def sample_provider_name() -> str:
    """The provider the current sample's default sandbox is running on.

    As ``sandbox_utils.live_provider_name`` tells it, from the running
    sandbox and without calling its ``connection()``.

    Raises:
        UnsupportedProviderError: When the sample has no sandbox, or the
            provider cannot be told.
    """
    try:
        env = sandbox()
    except (ValueError, TypeError, ProcessLookupError) as exc:
        raise UnsupportedProviderError(
            "The sample has no sandbox to tell the provider from, so its "
            f"separate verifier cannot be started: {exc}"
        ) from exc
    name = live_provider_name(env)
    if not name:
        raise UnsupportedProviderError(
            "Cannot tell which sandbox provider the sample is running on (its "
            f"sandbox is a {type(unwrap_sandbox(env)).__name__}; the name its "
            "class is registered under and the connection stored for the "
            "sample are both missing, or disagree), so its separate verifier "
            "cannot be started."
        )
    return name


def check_sample_provider() -> str:
    """Check that a separate verifier can start beside the current sample.

    Applied before the agent runs and again at scoring, to the provider the
    sample is running on, which a sandbox given to the eval may have changed
    since the task was loaded.

    Returns:
        The provider's name.

    Raises:
        UnsupportedProviderError: When the provider cannot be told, does not
            run separate verifiers, or does not run them beside an
            environment with more than one sandbox, which this sample has.
    """
    name = sample_provider_name()
    policy = provider_policy(name)
    if not policy.multi_service_agent and (sample_sandbox_count() or 1) > 1:
        raise UnsupportedProviderError(
            f"Separate verifiers are not supported on the {name!r} sandbox "
            "provider for a task whose environment has more than one compose "
            "service."
        )
    return name


def verifier_compose_config(
    plan: VerifierPlan,
    container_env: dict[str, str] | None = None,
    *,
    escape_interpolation: bool = False,
) -> ComposeConfig:
    """The compose config a verifier's sandbox is started from.

    Args:
        plan: The verifier plan.
        container_env: Environment for the container. Pass only values
            written in the task: the provider may write the config to disk
            and show it in its own output.
        escape_interpolation: Write every ``$`` in the config's values as
            ``$$``, for a provider that passes the config through Docker
            Compose (``ProviderPolicy.compose_interpolation``). Compose
            turns ``$$`` back into ``$`` and reads nothing from the host.

    Returns:
        A config with one ``default`` service.
    """
    compose: dict[str, Any] = dict(plan.compose)
    # As ``NAME=value`` entries: each is one string whatever the value looks
    # like, where a mapping's value such as ``1e3`` may be read back as a
    # number when the config goes through YAML.
    environment = [f"{name}={value}" for name, value in (container_env or {}).items()]
    if escape_interpolation:
        compose = _escape_interpolation(compose)
        # The name is part of the entry, so a ``$`` in it is escaped as well.
        environment = _escape_interpolation(environment)
    config = ComposeConfig.model_validate(compose)
    if environment:
        config.services["default"].environment = environment
    return config


@asynccontextmanager
async def verifier_sandbox(
    plan: VerifierPlan,
    *,
    provider: str,
    keep: bool,
    sample_id: int | str | None,
    container_env: dict[str, str] | None = None,
) -> AsyncIterator[SandboxEnvironment]:
    """Run a block with a fresh sandbox for the plan's verifier.

    The sandbox records its commands as sandbox events in the current
    transcript. It is removed when the block exits, also on cancellation,
    unless ``keep`` is set.

    Args:
        plan: The verifier plan.
        provider: Sandbox provider to start it on, from ``live_provider_name``.
        keep: Leave the sandbox running when the block exits and log how to
            attach. It stays registered with the provider, so Inspect still
            removes it at the end of the run unless the eval runs with
            ``--no-sandbox-cleanup``.
        sample_id: The sample's id, which providers use to name the sandbox.
        container_env: Environment for the verifier's container; see
            ``verifier_compose_config``.

    Yields:
        The verifier's default sandbox environment.

    Raises:
        UnsupportedProviderError: When ``provider`` is not supported or not
            installed.
        VerifierStartupTimeoutError: When start-up exceeds
            ``plan.start_timeout_sec``.
        VerifierStartupError: When the build or start fails otherwise.
    """
    policy = provider_policy(provider)
    internals = _internals()
    try:
        sandbox_type: type[SandboxEnvironment] = internals.registry_find_sandboxenv(
            provider
        )
    except ValueError as exc:
        raise UnsupportedProviderError(str(exc)) from exc
    config = verifier_compose_config(
        plan, container_env, escape_interpolation=policy.compose_interpolation
    )
    image = config.services["default"].image or plan.build_dir
    active = internals.sample_active()
    task_name = "verifier-" + str(getattr(active, "task", "harbor")).split("/")[-1]
    key: _BuildKey = (
        anyio.lowlevel.current_token(),
        active_run_id(),
        provider,
        image,
    )
    limit = plan.start_timeout_sec
    metadata: dict[str, Any] = {}
    if sample_id is not None:
        metadata["__sample_id__"] = sample_id

    async with concurrency(f"harbor-verifier/{provider}", MAX_VERIFIERS):
        if policy.task_init:
            build_sec = await _build_once(sandbox_type, task_name, config, plan, key)
        else:
            await _check_fingerprint(plan)
            build_sec = 0.0
        environments = await _start(
            sandbox_type,
            task_name,
            config,
            metadata,
            limit=limit,
            # The sample that built the image starts within what is left of
            # the limit; one that only waited for the build gets all of it.
            remaining=max(limit - build_sec, 1.0),
        )
        attach: str | None = None
        try:
            env = internals.proxy_type(next(iter(environments.values())))
            if keep:
                attach = await _attach_command(env)
            yield env
        finally:
            if keep:
                logger.warning(
                    "Verifier sandbox kept (keep_verifier_sandbox)%s. Inspect "
                    "removes it at the end of the run unless the eval uses "
                    "--no-sandbox-cleanup; `inspect sandbox cleanup %s` "
                    "removes kept ones.",
                    f". To attach: {attach}" if attach else "",
                    provider,
                )
            else:
                await _remove(sandbox_type, task_name, config, environments)


async def _build_once(
    sandbox_type: type[SandboxEnvironment],
    task_name: str,
    config: ComposeConfig,
    plan: VerifierPlan,
    key: _BuildKey,
) -> float:
    """Run the provider's ``task_init`` once per key; return the seconds it took.

    The limit applies to the sample that builds. A sample waiting on the lock
    is not timed, and afterwards finds the image built, the error of a build
    that failed twice, or nothing (after a first failure, a timeout or a
    cancellation), in which case it builds.
    """
    limit = plan.start_timeout_sec
    lock = _build_locks.setdefault(key, anyio.Lock())
    async with lock:
        if key in _failed_builds:
            raise VerifierStartupError(_failed_builds[key])
        if key in _built:
            return 0.0
        await _check_fingerprint(plan)
        started = time.monotonic()
        with _display_suspended(), anyio.move_on_after(limit) as scope:
            try:
                await sandbox_type.task_init(task_name, config)
            except TimeoutError as exc:
                raise VerifierStartupError(
                    f"The verifier sandbox's image could not be built: {_describe(exc)}"
                ) from exc
            except Exception as exc:
                message = (
                    f"The verifier sandbox's image could not be built: {_describe(exc)}"
                )
                _build_failures[key] = _build_failures.get(key, 0) + 1
                if _build_failures[key] >= _BUILD_ATTEMPTS:
                    _failed_builds[key] = message
                raise VerifierStartupError(message) from exc
        if scope.cancelled_caught:
            raise VerifierStartupTimeoutError(_timeout_message(limit))
        _built.add(key)
        return time.monotonic() - started


@contextmanager
def _display_suspended() -> Iterator[None]:
    """Suspend Inspect's display while a verifier's image is built.

    A provider's ``task_init`` may write build or pull output straight to the
    terminal, which a full-screen display would draw over. Inspect suspends
    its display around its own ``task_init`` calls for the same reason.
    Builds that overlap share one suspension, and it is always ended as if
    the block had returned: a display that is left on an error does not
    come back.
    """
    global _suspension, _suspended_builds
    if _suspended_builds == 0:
        _suspension = display().suspend_task_app()
        _suspension.__enter__()
    _suspended_builds += 1
    try:
        yield
    finally:
        _suspended_builds -= 1
        if _suspended_builds == 0 and _suspension is not None:
            suspension, _suspension = _suspension, None
            suspension.__exit__(None, None, None)


async def _check_fingerprint(plan: VerifierPlan) -> None:
    """Fail unless the build directory still hashes to the plan's image tag.

    A plan without a tag is for a prebuilt image only when its service has
    no ``build``; one that builds but could not be tagged at load is refused.

    Raises:
        VerifierStartupError: When the directory changed after the task was
            loaded, or cannot be read now or could not be then.
    """
    service: Any = plan.compose.get("services", {}).get("default") or {}
    if plan.image_tag is None:
        if service.get("build") is None:
            return
        raise VerifierStartupError(
            f"The verifier's build directory {plan.build_dir} could not be read "
            "to tag its image when the task was loaded, so the image is not built."
        )
    build_dir = Path(plan.build_dir)
    try:
        current = await anyio.to_thread.run_sync(
            content_image_tag, build_dir, plan.docker_image
        )
    except (OSError, OverflowError) as exc:
        raise VerifierStartupError(
            f"The verifier's build directory {plan.build_dir} cannot be read to "
            f"check that it is unchanged since the task was loaded: {_describe(exc)}"
        ) from exc
    if current != plan.image_tag:
        raise VerifierStartupError(
            f"The verifier's build directory {plan.build_dir} changed after the "
            f"task was loaded (it was {plan.image_tag}, it is now {current}), so "
            "its image is not built. Load the task again."
        )


async def _start(
    sandbox_type: type[SandboxEnvironment],
    task_name: str,
    config: ComposeConfig,
    metadata: dict[str, Any],
    *,
    limit: float,
    remaining: float,
) -> dict[str, SandboxEnvironment]:
    """Start the environment within what remains of the start-up limit."""
    environments: dict[str, SandboxEnvironment] = {}
    with anyio.move_on_after(remaining) as scope:
        try:
            environments = await sandbox_type.sample_init(task_name, config, metadata)
        except Exception as exc:
            raise VerifierStartupError(
                f"The verifier sandbox failed to start: {_describe(exc)}"
            ) from exc
    if scope.cancelled_caught:
        raise VerifierStartupTimeoutError(_timeout_message(limit))
    if not environments:
        raise VerifierStartupError(
            "The verifier sandbox failed to start: the provider returned no environment"
        )
    return environments


async def _remove(
    sandbox_type: type[SandboxEnvironment],
    task_name: str,
    config: ComposeConfig,
    environments: dict[str, SandboxEnvironment],
) -> None:
    """Remove a verifier's sandbox, even when scoring was cancelled.

    A failure is logged and never raised, so it cannot replace the error that
    ended scoring; Inspect's end-of-run clean-up is the backup.
    """
    with anyio.CancelScope(shield=True):
        with anyio.move_on_after(_CLEANUP_TIMEOUT_SEC) as scope:
            try:
                await sandbox_type.sample_cleanup(
                    task_name, config, environments, False
                )
            except Exception as exc:
                logger.warning("Removing the verifier sandbox failed: %s", exc)
        if scope.cancelled_caught:
            logger.warning(
                "Removing the verifier sandbox did not finish within %d seconds",
                _CLEANUP_TIMEOUT_SEC,
            )


async def _attach_command(env: SandboxEnvironment) -> str | None:
    """The shell command that connects to ``env``, where the provider has one."""
    try:
        return (await env.connection()).command
    except Exception:
        return None


def _escape_interpolation(value: Any) -> Any:
    """``value`` with ``$`` doubled in every string below it; keys are kept."""
    if isinstance(value, str):
        return value.replace("$", "$$")
    if isinstance(value, dict):
        items = cast(dict[Any, Any], value).items()
        return {key: _escape_interpolation(item) for key, item in items}
    if isinstance(value, list):
        return [_escape_interpolation(item) for item in cast(list[Any], value)]
    return value


@cache
def _internals() -> _Internals:
    """Import the Inspect internals used in this module, or explain."""
    try:
        from inspect_ai.log._samples import sample_active
        from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
        from inspect_ai.util._sandbox.registry import registry_find_sandboxenv
    except ImportError as exc:
        raise InspectInternalsError(_internals_message(str(exc))) from exc
    return _Internals(
        registry_find_sandboxenv=registry_find_sandboxenv,
        proxy_type=SandboxEnvironmentProxy,
        sample_active=sample_active,
    )


def _internals_message(missing: str) -> str:
    return (
        "inspect_harbor runs separate-mode verifiers through parts of inspect-ai "
        f"that the installed version does not have ({missing}). They were "
        f"checked against inspect-ai {TESTED_INSPECT_VERSION}; install that "
        "version, or a release of inspect_harbor that supports yours."
    )


def _timeout_message(limit: float) -> str:
    return (
        "The verifier sandbox's start-up timed out "
        f"([environment].build_timeout_sec is {limit:g} seconds)"
    )


def _describe(exc: BaseException) -> str:
    """An exception's message, for ones that keep it outside ``str()``."""
    return str(getattr(exc, "message", "") or exc or type(exc).__name__)

"""Tests for starting a separate verifier's sandbox."""

from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from helpers import (
    FAKE_PROVIDER,
    NEEDS_POSIX_HOST,
    FakeProvider,
    RootedSandbox,
    make_separate_task,
)
from inspect_ai.log._samples import _sample_active  # pyright: ignore[reportPrivateUsage]
from inspect_ai.util import SandboxConnection
from inspect_ai.util._sandbox.context import (
    sandbox_default_context_var,
    sandbox_environments_context_var,
)
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
from inspect_harbor._harbor import verifier_sandbox as module
from inspect_harbor._harbor.task_dir import HarborTask
from inspect_harbor._harbor.verifier_plan import VerifierPlan, resolve_verifier_plan
from inspect_harbor._harbor.verifier_sandbox import (
    ProviderPolicy,
    UnsupportedProviderError,
    VerifierStartupError,
    VerifierStartupTimeoutError,
    check_sample_provider,
    sample_provider_name,
    verifier_compose_config,
    verifier_sandbox,
)


@pytest.fixture(autouse=True)
def provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A clean fake provider that builds images in ``task_init``, as Docker does."""
    FakeProvider.reset(tmp_path / "sandboxes")
    monkeypatch.setitem(module.SUPPORTED_PROVIDERS, FAKE_PROVIDER, _policy())
    yield


def _policy(**changes: bool) -> ProviderPolicy:
    fields = {
        "task_init": True,
        "compose_interpolation": False,
        "multi_service_agent": True,
        "container_hardening": True,
    }
    return ProviderPolicy(**{**fields, **changes})


def _plan(tmp_path: Path, toml: str = "", dirname: str = "task") -> VerifierPlan:
    """The plan of a task whose verifier is built from ``environment/``."""
    task_dir = make_separate_task(tmp_path, toml=toml, dirname=dirname)
    # A Dockerfile of its own, so each task has its own image tag.
    (task_dir / "environment" / "Dockerfile").write_text(
        f"FROM {dirname}\n", encoding="utf-8"
    )
    plan = resolve_verifier_plan(HarborTask(task_dir))
    assert plan is not None and plan.image_tag is not None
    return plan


async def _start(plan: VerifierPlan, **kwargs: Any) -> None:
    async with verifier_sandbox(
        plan, provider=FAKE_PROVIDER, keep=False, sample_id="s1", **kwargs
    ):
        pass


def _sample(env: Any, connection_type: str | None) -> None:
    """Make ``env`` the current sample's default sandbox, as Inspect does."""
    sandbox_environments_context_var.set({"default": SandboxEnvironmentProxy(env)})
    sandbox_default_context_var.set("default")
    connections = (
        {"default": SandboxConnection(type=connection_type, command="attach")}
        if connection_type
        else {}
    )
    _sample_active.set(SimpleNamespace(sandboxes=connections))  # type: ignore[arg-type]


class _Unregistered(RootedSandbox):
    """A sandbox class with no provider registration, like a service class."""


# FakeProvider is registered; a subclass made here is not a different provider.
@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("registered", "connection_type", "expected"),
    [
        pytest.param(True, None, FAKE_PROVIDER, id="class-only"),
        pytest.param(True, FAKE_PROVIDER, FAKE_PROVIDER, id="both-agree"),
        pytest.param(False, "daytona", "daytona", id="connection-only"),
        pytest.param(True, "docker", None, id="disagree"),
        pytest.param(False, None, None, id="neither"),
    ],
)
async def test_live_provider_comes_from_the_class_then_the_stored_connection(
    tmp_path: Path, registered: bool, connection_type: str | None, expected: str | None
) -> None:
    """The provider is named without asking the sandbox for a connection."""
    cls = FakeProvider if registered else _Unregistered
    env = cls(tmp_path / "agent")

    async def no_connection(**kwargs: Any) -> SandboxConnection:
        raise AssertionError("connection() must not be called to identify")

    env.connection = no_connection  # type: ignore[method-assign]
    _sample(env, connection_type)

    if expected is None:
        with pytest.raises(UnsupportedProviderError):
            sample_provider_name()
    else:
        assert sample_provider_name() == expected


@NEEDS_POSIX_HOST
async def test_multi_sandbox_sample_is_refused_where_the_policy_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live check repeats the load-time rule for multi-service environments."""
    env = FakeProvider(tmp_path / "agent")
    _sample(env, FAKE_PROVIDER)
    assert check_sample_provider() == FAKE_PROVIDER

    monkeypatch.setitem(
        module.SUPPORTED_PROVIDERS, FAKE_PROVIDER, _policy(multi_service_agent=False)
    )
    assert check_sample_provider() == FAKE_PROVIDER
    sandbox_environments_context_var.set(
        {"default": SandboxEnvironmentProxy(env), "database": env}
    )
    with pytest.raises(UnsupportedProviderError, match="more than one compose service"):
        check_sample_provider()


async def test_plan_that_builds_without_a_tag_is_never_started(tmp_path: Path) -> None:
    """No tag means prebuilt only when the service has no build."""
    plan = _plan(tmp_path)
    service = {
        k: v for k, v in plan.compose["services"]["default"].items() if k != "image"
    }
    assert "build" in service
    untagged = plan.model_copy(
        update={"image_tag": None, "compose": {"services": {"default": service}}}
    )

    with pytest.raises(VerifierStartupError, match="could not be read to tag"):
        await _start(untagged)
    assert FakeProvider.builds == [] and FakeProvider.started == []


async def test_unsupported_provider_is_refused_before_anything_starts(
    tmp_path: Path,
) -> None:
    """A provider outside the supported list never gets a verifier."""
    with pytest.raises(UnsupportedProviderError, match="'local'"):
        async with verifier_sandbox(
            _plan(tmp_path), provider="local", keep=False, sample_id="s1"
        ):
            pass
    assert FakeProvider.started == []


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("ending", ["returns", "raises", "cancelled"])
async def test_verifier_is_removed_however_the_block_ends(
    tmp_path: Path, ending: str
) -> None:
    """The sandbox records events, and is cleaned up even when cancelled."""
    plan = _plan(tmp_path)

    async def use() -> None:
        async with verifier_sandbox(
            plan, provider=FAKE_PROVIDER, keep=False, sample_id="s1"
        ) as env:
            assert isinstance(env, SandboxEnvironmentProxy)
            assert FakeProvider.cleaned == []
            if ending == "raises":
                raise RuntimeError("grading failed")
            if ending == "cancelled":
                await anyio.sleep_forever()

    if ending == "raises":
        with pytest.raises(RuntimeError, match="grading failed"):
            await use()
    elif ending == "cancelled":
        with anyio.move_on_after(0.2):
            await use()
    else:
        await use()

    [(task_name, config, env)] = FakeProvider.started
    assert task_name.startswith("verifier-")
    assert config.services["default"].image == plan.image_tag
    assert FakeProvider.cleaned == [env]


@NEEDS_POSIX_HOST
async def test_kept_verifier_is_not_removed(tmp_path: Path) -> None:
    """Keeping skips only this module's removal; the provider still knows it."""
    async with verifier_sandbox(
        _plan(tmp_path), provider=FAKE_PROVIDER, keep=True, sample_id="s1"
    ):
        pass
    assert len(FakeProvider.started) == 1
    assert FakeProvider.cleaned == []


@NEEDS_POSIX_HOST
async def test_image_is_built_once_for_concurrent_samples(tmp_path: Path) -> None:
    """Samples that share an image wait for one build."""
    plan = _plan(tmp_path)
    FakeProvider.build_delay = 0.2

    async with anyio.create_task_group() as tg:
        for _ in range(3):
            tg.start_soon(_start, plan)

    assert len(FakeProvider.builds) == 1
    assert len(FakeProvider.started) == 3


@NEEDS_POSIX_HOST
async def test_provider_without_task_init_is_never_given_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a provider whose policy says so has ``task_init`` called late."""
    monkeypatch.setitem(
        module.SUPPORTED_PROVIDERS, FAKE_PROVIDER, _policy(task_init=False)
    )
    await _start(_plan(tmp_path))
    assert FakeProvider.builds == []
    assert len(FakeProvider.started) == 1


@NEEDS_POSIX_HOST
async def test_build_failure_is_remembered_after_it_happens_twice(
    tmp_path: Path,
) -> None:
    """One failure may be passing; a second is kept; a timeout never counts."""
    slow = _plan(tmp_path, "[environment]\nbuild_timeout_sec = 0.2\n", "slow")
    FakeProvider.build_delay = 5
    for _ in range(3):
        with pytest.raises(VerifierStartupTimeoutError, match="0.2 seconds"):
            await _start(slow)
    # The same image with time to build is built: no timeout was kept.
    FakeProvider.build_delay = 0
    await _start(slow)
    assert len(FakeProvider.builds) == 4

    flaky = _plan(tmp_path, dirname="flaky")
    FakeProvider.build_error = RuntimeError("registry is busy")
    with pytest.raises(VerifierStartupError, match="registry is busy"):
        await _start(flaky)
    # The next sample builds again, and this time it works.
    FakeProvider.build_error = None
    await _start(flaky)
    assert len(FakeProvider.builds) == 6

    broken = _plan(tmp_path, dirname="broken")
    FakeProvider.build_error = RuntimeError("no such base image")
    for _ in range(3):
        with pytest.raises(VerifierStartupError, match="no such base image"):
            await _start(broken)
    # Built twice, then the stored error without a third build.
    assert len(FakeProvider.builds) == 8

    timing_out = _plan(tmp_path, dirname="timing-out")
    FakeProvider.build_error = TimeoutError("the pull timed out")
    for _ in range(3):
        with pytest.raises(VerifierStartupError, match="the pull timed out"):
            await _start(timing_out)
    # A timeout the provider raises is not kept either: built each time.
    FakeProvider.build_error = None
    await _start(timing_out)
    assert len(FakeProvider.builds) == 12


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("fails", [False, True])
async def test_display_is_suspended_while_the_image_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Build output goes to the terminal, which a full-screen display owns.

    Builds under way together share one suspension, and it ends as if nothing
    had failed: the display does not come back from one left on an error.
    """
    events: list[object] = []

    class Display:
        @contextmanager
        def suspend_task_app(self) -> Iterator[None]:
            events.append("suspended")
            try:
                yield
            except BaseException as exc:
                events.append(exc)
                raise
            finally:
                events.append(len(FakeProvider.builds))

    monkeypatch.setattr(module, "display", Display)
    FakeProvider.build_delay = 0.2
    FakeProvider.build_error = RuntimeError("no such base image") if fails else None

    async def start(dirname: str) -> None:
        with suppress(VerifierStartupError):
            await _start(_plan(tmp_path, dirname=dirname))

    async with anyio.create_task_group() as group:
        group.start_soon(start, "one")
        group.start_soon(start, "two")

    assert events == ["suspended", 2]


@pytest.mark.parametrize(
    ("delay", "error", "expected"),
    [
        pytest.param(5, None, VerifierStartupTimeoutError, id="timeout"),
        pytest.param(0, RuntimeError("no capacity"), VerifierStartupError, id="error"),
    ],
)
async def test_start_is_bounded_and_its_failure_is_an_error(
    tmp_path: Path, delay: float, error: Exception | None, expected: type[Exception]
) -> None:
    """Start-up is limited by ``[environment].build_timeout_sec``."""
    plan = _plan(tmp_path, "[environment]\nbuild_timeout_sec = 0.3\n")
    FakeProvider.start_delay = delay
    FakeProvider.start_error = error

    with anyio.fail_after(10), pytest.raises(expected):
        await _start(plan)
    assert FakeProvider.cleaned == []


@NEEDS_POSIX_HOST
async def test_start_after_a_long_build_still_gets_a_second(tmp_path: Path) -> None:
    """The sample that built the image is not left without time to start."""
    plan = _plan(tmp_path, "[environment]\nbuild_timeout_sec = 0.6\n")
    # The build leaves 0.2 seconds of the limit, less than the start takes.
    FakeProvider.build_delay = 0.4
    FakeProvider.start_delay = 0.4

    with anyio.fail_after(10):
        await _start(plan)

    assert len(FakeProvider.started) == 1


async def test_changed_build_directory_is_not_built(tmp_path: Path) -> None:
    """The image tag is a hash taken at load; a later change is an error."""
    plan = _plan(tmp_path)
    Path(plan.build_dir, "Dockerfile").write_text(
        "FROM something-else\n", encoding="utf-8"
    )

    with pytest.raises(VerifierStartupError, match="changed after the task was loaded"):
        await _start(plan)
    assert FakeProvider.builds == [] and FakeProvider.started == []


@NEEDS_POSIX_HOST
async def test_container_gets_only_the_environment_it_is_given(tmp_path: Path) -> None:
    """The stored plan has no environment; the caller chooses what is set."""
    plan = _plan(tmp_path, '[environment.env]\nMODE = "grading"\n')
    assert "environment" not in plan.compose["services"]["default"]

    await _start(plan, container_env={"MODE": "grading"})

    [(_, config, _)] = FakeProvider.started
    assert config.services["default"].environment == ["MODE=grading"]


def test_dollar_signs_are_escaped_only_where_compose_would_read_them(
    tmp_path: Path,
) -> None:
    """A ``$`` in any value is doubled for a provider that interpolates."""
    task_dir = make_separate_task(
        tmp_path, toml='[verifier.environment]\ndocker_image = "img:${TAG}"\n'
    )
    plan = resolve_verifier_plan(HarborTask(task_dir))
    assert plan is not None
    env = {"EMBEDDED": "k=${HOST_KEY}", "PRICE": "$5", "PLAIN": "x", "$NAME": "n"}

    escaped = verifier_compose_config(plan, env, escape_interpolation=True)
    plain = verifier_compose_config(plan, env)

    assert escaped.services["default"].image == "img:$${TAG}"
    # One ``NAME=value`` string each, so no value is read as anything else.
    assert escaped.services["default"].environment == [
        "EMBEDDED=k=$${HOST_KEY}",
        "PRICE=$$5",
        "PLAIN=x",
        "$$NAME=n",
    ]
    assert plain.services["default"].image == "img:${TAG}"
    assert plain.services["default"].environment == [
        "EMBEDDED=k=${HOST_KEY}",
        "PRICE=$5",
        "PLAIN=x",
        "$NAME=n",
    ]
    # The stored plan is not changed by either.
    assert plan.compose["services"]["default"]["image"] == "img:${TAG}"


@NEEDS_POSIX_HOST
async def test_provider_policy_decides_whether_values_are_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The config a compose-interpolating provider is started with is escaped."""
    monkeypatch.setitem(
        module.SUPPORTED_PROVIDERS, FAKE_PROVIDER, _policy(compose_interpolation=True)
    )

    await _start(_plan(tmp_path), container_env={"EMBEDDED": "k=${HOST_KEY}"})

    [(_, config, _)] = FakeProvider.started
    assert config.services["default"].environment == ["EMBEDDED=k=$${HOST_KEY}"]


async def test_changed_build_directory_is_not_started_where_nothing_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider that builds at start is held to the directory loaded, too."""
    monkeypatch.setitem(
        module.SUPPORTED_PROVIDERS, FAKE_PROVIDER, _policy(task_init=False)
    )
    plan = _plan(tmp_path)
    Path(plan.build_dir, "Dockerfile").write_text(
        "FROM something-else\n", encoding="utf-8"
    )

    with pytest.raises(VerifierStartupError, match="changed after the task was loaded"):
        await _start(plan)
    assert FakeProvider.started == []


@NEEDS_POSIX_HOST
async def test_no_more_verifiers_run_at_once_than_the_cap(tmp_path: Path) -> None:
    """A verifier waits for one of the provider's slots."""
    plan = _plan(tmp_path)
    release = anyio.Event()

    async def hold() -> None:
        async with verifier_sandbox(
            plan, provider=FAKE_PROVIDER, keep=False, sample_id="s1"
        ):
            await release.wait()

    running = 0
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            for _ in range(module.MAX_VERIFIERS + 2):
                tg.start_soon(hold)
            await anyio.sleep(0.3)
            running = len(FakeProvider.started)
            release.set()
    assert running == module.MAX_VERIFIERS
    assert len(FakeProvider.started) == module.MAX_VERIFIERS + 2

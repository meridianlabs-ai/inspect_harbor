"""Tests for Harbor task."""

import logging
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from helpers import make_separate_task, make_task
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
from inspect_harbor._harbor.models import HealthcheckConfig
from inspect_harbor._harbor.task import (
    UnsupportedTaskFeatureError,
    _disambiguate_sample_ids,
    harbor,
    load_harbor_tasks,
)
from inspect_harbor._harbor.task_dir import HarborTask
from inspect_harbor._harbor.verifier_plan import (
    ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR,
    REFUSAL_RELATIVE_ARTIFACT,
    REFUSAL_SIDECAR_EVIDENCE,
    REFUSAL_UNENFORCED_ALLOWLIST,
    REFUSAL_UNREADABLE_BUILD_DIR,
    REFUSAL_VERIFIER_COMPOSE,
    VERIFIER_PLAN_METADATA_KEY,
)
from inspect_harbor._harbor.verifier_sandbox import InspectInternalsError


def _make_harbor_task_mock(
    name: str = "test-task",
    task_dir: Path | None = None,
    has_steps: bool = False,
    os: str = "linux",
    network_mode: str = "public",
) -> Mock:
    """Create a Mock HarborTask wired up for ``_build_harbor_tasks``'s validator.

    ``HarborTask.config`` is set in ``__init__`` from ``task.toml`` — it isn't
    a class attribute, so ``Mock(spec=HarborTask)`` doesn't expose it. We
    attach a plain Mock with the ``[environment]`` defaults the validator reads.
    """
    m = Mock(spec=HarborTask)
    m.has_steps = has_steps
    m.name = name
    m.task_dir = task_dir or Path("/tmp")
    m.config = Mock()
    m.config.environment.os = os
    m.config.environment.healthcheck = None
    m.config.environment.mcp_servers = []
    m.config.environment.skills_dir = None
    m.config.environment.network_mode = network_mode
    m.config.agent.network_mode = None
    m.config.verifier.network_mode = None
    return m


def test_load_local_single_task():
    """Test loading a single local task."""
    with (
        patch("inspect_harbor._harbor.task._load_local_path") as mock_load_local,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        # Setup mocks - _load_local_path returns list of Path objects
        task_path = Path("/local/path/to/task")
        mock_load_local.return_value = [task_path]

        mock_task = _make_harbor_task_mock(name="test-task", task_dir=task_path)
        mock_harbor_task.return_value = mock_task

        # Execute
        result = load_harbor_tasks(path="/local/path/to/task")

        # Assert
        assert len(result) == 1
        assert result[0] == mock_task
        mock_load_local.assert_called_once_with(
            Path("/local/path/to/task"),
            None,  # dataset_task_names
            None,  # dataset_exclude_task_names
            None,  # n_tasks
            False,  # disable_verification
        )
        mock_harbor_task.assert_called_once_with(
            task_dir=task_path, disable_verification=False
        )


def test_load_git_task():
    """Test loading a task from git repository."""
    with (
        patch("inspect_harbor._harbor.task._load_git_task") as mock_load_git,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        # Setup mocks - _load_git_task returns list of Path objects
        task_path = Path("/cache/downloaded/task")
        mock_load_git.return_value = [task_path]

        mock_task = _make_harbor_task_mock(name="git-task", task_dir=task_path)
        mock_harbor_task.return_value = mock_task

        # Execute
        result = load_harbor_tasks(
            path="task-name",
            task_git_url="https://github.com/org/repo",
            task_git_commit_id="abc123",
        )

        # Assert
        assert len(result) == 1
        assert result[0] == mock_task
        mock_load_git.assert_called_once_with(
            Path("task-name"),
            "https://github.com/org/repo",
            "abc123",
            False,  # overwrite_cache default
        )
        mock_harbor_task.assert_called_once_with(
            task_dir=task_path, disable_verification=False
        )


def test_load_local_dataset():
    """Test loading multiple tasks from a local dataset directory."""
    with (
        patch("inspect_harbor._harbor.task._load_local_path") as mock_load_local,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        # Setup mocks - _load_local_path returns list of Path objects
        task_path_1 = Path("/dataset/task1")
        task_path_2 = Path("/dataset/task2")
        mock_load_local.return_value = [task_path_1, task_path_2]

        mock_task_1 = _make_harbor_task_mock(name="task1", task_dir=task_path_1)
        mock_task_2 = _make_harbor_task_mock(name="task2", task_dir=task_path_2)
        mock_harbor_task.side_effect = [mock_task_1, mock_task_2]

        # Execute
        result = load_harbor_tasks(path="/dataset", n_tasks=2)

        # Assert
        assert len(result) == 2
        assert result[0].name == "task1"
        assert result[1].name == "task2"
        mock_load_local.assert_called_once_with(
            Path("/dataset"),
            None,  # dataset_task_names
            None,  # dataset_exclude_task_names
            2,  # n_tasks
            False,  # disable_verification
        )


def test_load_from_package():
    """Test loading tasks from a package-based dataset (Harbor 0.3.0+)."""
    with (
        patch("inspect_harbor._harbor.task._load_from_package") as mock_load_package,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        task_path = Path("/cache/packages/harbor/hello-world")
        mock_load_package.return_value = [task_path]

        mock_task = _make_harbor_task_mock(
            name="harbor/hello-world", task_dir=task_path
        )
        mock_harbor_task.return_value = mock_task

        result = load_harbor_tasks(
            package_name="harbor/hello-world", package_ref="latest"
        )

        assert len(result) == 1
        assert result[0] == mock_task
        mock_load_package.assert_called_once_with(
            "harbor/hello-world",
            "latest",
            None,  # dataset_task_names
            None,  # dataset_exclude_task_names
            None,  # n_tasks
            False,  # overwrite_cache default
        )


@pytest.mark.parametrize(
    "kwargs,expected_match",
    [
        (
            {"has_steps": True},
            r"Multi-step tasks: \['blocking-task'\]",
        ),
        (
            {"os": "windows"},
            r"Windows containers .*\['blocking-task'\]",
        ),
    ],
    ids=["multi_step", "windows_os"],
)
def test_build_harbor_tasks_blocks_unsupported_features(
    kwargs: dict[str, Any], expected_match: str
) -> None:
    """Multi-step and Windows-OS tasks raise ``NotImplementedError`` from the validator."""
    with (
        patch("inspect_harbor._harbor.task._load_local_path") as mock_load_local,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        mock_load_local.return_value = [Path("/some/blocking/task")]
        mock_harbor_task.return_value = _make_harbor_task_mock(
            name="blocking-task", **kwargs
        )

        with pytest.raises(NotImplementedError, match=expected_match):
            load_harbor_tasks(path="/some/blocking/task")


def test_build_harbor_tasks_blocks_task_shipping_trajectory(tmp_path: Path) -> None:
    """Tasks shipping prior context as ``trajectory.json`` raise ``NotImplementedError``.

    Harbor 0.22+ seeds the agent's session with a task's ATIF trajectory
    before the run (failing fast when the agent can't load it). We can't seed
    the react agent, and running without the context the instruction assumes
    would produce misleading scores.
    """
    (tmp_path / "trajectory.json").write_text("{}", encoding="utf-8")
    with (
        patch("inspect_harbor._harbor.task._load_local_path") as mock_load_local,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        mock_load_local.return_value = [tmp_path]
        mock_harbor_task.return_value = _make_harbor_task_mock(
            name="trajectory-task", task_dir=tmp_path
        )

        with pytest.raises(
            NotImplementedError, match=r"trajectory\.json.*\['trajectory-task'\]"
        ):
            load_harbor_tasks(path=str(tmp_path))


_SINGLE_SERVICE_COMPOSE = """\
services:
  default:
    image: python:3.12
"""

_TWO_SERVICE_COMPOSE = (
    _SINGLE_SERVICE_COMPOSE
    + """\
  database:
    image: postgres:16
"""
)


# No agent service: the converter adds ``main`` beside the sidecar.
_SIDECAR_ONLY_COMPOSE = """\
services:
  database:
    image: postgres:16
"""


# The agent's service, flagged with a string the conversion reads as true.
_QUOTED_X_DEFAULT_COMPOSE = """\
services:
  app:
    image: python:3.12
    x-default: "true"
"""


@pytest.mark.parametrize(
    "compose,sandbox_env_name,services",
    [
        (_TWO_SERVICE_COMPOSE, "modal", None),
        (_TWO_SERVICE_COMPOSE, "docker", 2),
        (_SINGLE_SERVICE_COMPOSE, "modal", 1),
        (_SINGLE_SERVICE_COMPOSE, "docker", 1),
        (_SIDECAR_ONLY_COMPOSE, "modal", None),
        (_SIDECAR_ONLY_COMPOSE, "docker", 2),
        (_QUOTED_X_DEFAULT_COMPOSE, "modal", 1),
    ],
    ids=[
        "two_services_modal",
        "two_services_docker",
        "one_service_modal",
        "one_service_docker",
        "sidecar_only_modal",
        "sidecar_only_docker",
        "quoted_x_default_modal",
    ],
)
def test_multi_service_environment_is_refused_on_modal(
    tmp_path: Path, compose: str, sandbox_env_name: str, services: int | None
) -> None:
    """A task that runs several services is refused on Modal.

    We run a task on Modal as a single sandbox, so the other services would not
    start and the scores would be misleading. The same task loads on Docker,
    and a single-service compose file loads on Modal. ``services`` is the
    number of services the loaded sample has, or ``None`` when the load is
    refused.
    """
    refused = services is None
    task_dir = make_task(tmp_path, dirname="compose-task")
    (task_dir / "environment" / "docker-compose.yaml").write_text(
        compose, encoding="utf-8"
    )

    if refused:
        with pytest.raises(
            UnsupportedTaskFeatureError,
            match=r"more than one compose service are not supported on Modal"
            r".*\['compose-task'\]",
        ):
            harbor(path=task_dir, sandbox_env_name=sandbox_env_name)
    else:
        task = harbor(path=task_dir, sandbox_env_name=sandbox_env_name)
        sample = task.dataset[0]
        assert sample.sandbox is not None
        assert sample.sandbox.type == sandbox_env_name
        assert len(sample.sandbox.config.services) == services


@pytest.mark.parametrize(
    "compose",
    [
        # ``${APP_KEY}`` comes from ``[environment.env]``, whose host
        # variable is not set.
        'services:\n  main:\n    build: .\n    environment: ["APP_KEY=${APP_KEY}"]\n',
        "services:\n  main: [unclosed\n",
        # Not a file at all.
        None,
    ],
    ids=["unresolved_variable", "invalid_yaml", "directory"],
)
def test_modal_refusal_keeps_the_unsupported_feature_error_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compose: str | None
) -> None:
    """An unsupported task is reported as such on Modal, whatever its compose file.

    The Modal refusal goes by the converted environment, so a compose file
    that cannot be converted does not come before the unsupported-feature
    report.
    """
    monkeypatch.delenv("REVIEW_MISSING_KEY", raising=False)
    task_dir = make_task(
        tmp_path,
        dirname="compose-task",
        toml='[environment.env]\nAPP_KEY = "${REVIEW_MISSING_KEY}"\n',
    )
    (task_dir / "trajectory.json").write_text("{}", encoding="utf-8")
    compose_path = task_dir / "environment" / "docker-compose.yaml"
    if compose is None:
        compose_path.mkdir()
    else:
        compose_path.write_text(compose, encoding="utf-8")

    with pytest.raises(NotImplementedError, match=r"trajectory\.json"):
        harbor(path=task_dir, sandbox_env_name="modal")


@pytest.mark.parametrize(
    "compose,dockerfile,message",
    [
        (
            "services:\n  main:\n    image: python:3.12\n  db:\n    typo: xxx\n",
            True,
            "Unknown field: 'typo'",
        ),
        # A sidecar alone, with nothing to run ``main`` from.
        (_SIDECAR_ONLY_COMPOSE, False, "declares no `main` service"),
    ],
    ids=["unknown_field", "no_agent_image"],
)
def test_modal_refusal_does_not_replace_a_compose_error(
    tmp_path: Path, compose: str, dockerfile: bool, message: str
) -> None:
    """A compose file the conversion rejects fails with that error on Modal too."""
    task_dir = make_task(tmp_path, dirname="compose-task")
    (task_dir / "environment" / "docker-compose.yaml").write_text(
        compose, encoding="utf-8"
    )
    if not dockerfile:
        (task_dir / "environment" / "Dockerfile").unlink()

    for sandbox_env_name in ("modal", "docker"):
        with pytest.raises(ValueError, match=message):
            harbor(path=task_dir, sandbox_env_name=sandbox_env_name)


_CPUS_VAR = """\
    cpus: ${CPUS}
"""


@pytest.mark.parametrize(
    "compose,refused",
    [
        (_SINGLE_SERVICE_COMPOSE + _CPUS_VAR, False),
        (_TWO_SERVICE_COMPOSE + _CPUS_VAR, True),
    ],
    ids=["one_service", "two_services"],
)
def test_modal_service_count_does_not_need_resource_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compose: str, refused: bool
) -> None:
    """Counting services on Modal works for a compose file that needs overrides.

    ``${CPUS}`` here only resolves through ``override_cpus`` (the task sets no
    CPU count), and the service's ``cpus`` must be a number, so the compose
    file can only be read once the override is applied.
    """
    monkeypatch.delenv("CPUS", raising=False)
    task_dir = make_task(tmp_path, dirname="compose-task")
    (task_dir / "environment" / "docker-compose.yaml").write_text(
        compose, encoding="utf-8"
    )

    def load() -> Any:
        return harbor(path=task_dir, sandbox_env_name="modal", override_cpus=2)

    if refused:
        with pytest.raises(NotImplementedError, match="not supported on Modal"):
            load()
    else:
        assert load().dataset[0].sandbox.config.services["default"].cpus == 2.0


def test_unsupported_features_raise_a_named_error(tmp_path: Path) -> None:
    """Refused features raise ``UnsupportedTaskFeatureError`` with one reason each."""
    task_dir = make_task(
        tmp_path,
        '[environment]\nos = "windows"\n',
        test_name="test.bat",
        dirname="win-task",
    )
    (task_dir / "trajectory.json").write_text("{}", encoding="utf-8")

    with pytest.raises(UnsupportedTaskFeatureError) as exc_info:
        load_harbor_tasks(path=task_dir)

    assert isinstance(exc_info.value, NotImplementedError)
    reasons = exc_info.value.reasons
    assert len(reasons) == 2
    assert reasons[0].startswith("Windows containers") and "win-task" in reasons[0]
    assert reasons[1].startswith("Prior-context tasks") and "win-task" in reasons[1]
    assert all(reason in str(exc_info.value) for reason in reasons)


def test_load_local_task_disable_verification_threaded_to_constructor():
    """``disable_verification=True`` reaches the ``HarborTask`` constructor.

    Harbor >=0.17 validates tests in ``Task.__init__`` by default, so a task
    that passed ``is_valid_dir(disable_verification=True)`` would still raise
    on construction unless the flag is threaded through.
    """
    with (
        patch("inspect_harbor._harbor.task._load_local_path") as mock_load_local,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        task_path = Path("/local/path/to/task")
        mock_load_local.return_value = [task_path]
        mock_harbor_task.return_value = _make_harbor_task_mock(task_dir=task_path)

        load_harbor_tasks(path="/local/path/to/task", disable_verification=True)

        mock_harbor_task.assert_called_once_with(
            task_dir=task_path, disable_verification=True
        )


def test_build_harbor_tasks_warns_on_allowlist_network_mode(
    caplog: pytest.LogCaptureFixture,
):
    """``network_mode = 'allowlist'`` loads with a degraded-fidelity warning.

    A plain compose project cannot enforce an egress allowlist (that's
    Harbor's sidecar), so the task runs with full network access instead.
    """
    with (
        patch("inspect_harbor._harbor.task._load_local_path") as mock_load_local,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        task_path = Path("/some/allowlist/task")
        mock_load_local.return_value = [task_path]
        mock_harbor_task.return_value = _make_harbor_task_mock(
            name="allowlist-task", task_dir=task_path, network_mode="allowlist"
        )

        with caplog.at_level("WARNING", logger="inspect_harbor._harbor.task"):
            result = load_harbor_tasks(path="/some/allowlist/task")

        assert len(result) == 1
        assert re.search(r"allowlist.*\['allowlist-task'\]", caplog.text)


@pytest.mark.parametrize(
    "agent_mode,verifier_mode,expect_warning",
    [
        ("no-network", None, True),
        (None, "allowlist", True),
        ("public", None, False),
        (None, None, False),
    ],
    ids=["agent-differs", "verifier-differs", "same-as-environment", "unset"],
)
def test_build_harbor_tasks_warns_on_per_phase_network_mode(
    caplog: pytest.LogCaptureFixture,
    agent_mode: str | None,
    verifier_mode: str | None,
    expect_warning: bool,
):
    """A per-phase network policy that differs from the environment's is degraded.

    Harbor switches egress policy between the agent and verifier phases;
    inspect_ai cannot change a running sandbox's networking, so the
    ``[environment]`` mode applies to both and the loader says so.
    """
    with (
        patch("inspect_harbor._harbor.task._load_local_path") as mock_load_local,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        task_path = Path("/some/phased/task")
        mock_load_local.return_value = [task_path]
        task_mock = _make_harbor_task_mock(name="phased-task", task_dir=task_path)
        task_mock.config.agent.network_mode = agent_mode
        task_mock.config.verifier.network_mode = verifier_mode
        mock_harbor_task.return_value = task_mock

        with caplog.at_level("WARNING", logger="inspect_harbor._harbor.task"):
            result = load_harbor_tasks(path="/some/phased/task")

        assert len(result) == 1
        assert bool(re.search(r"network_mode.*\['phased-task'\]", caplog.text)) is (
            expect_warning
        )


def test_build_harbor_tasks_does_not_warn_on_healthcheck(
    caplog: pytest.LogCaptureFixture,
):
    """``[environment].healthcheck`` is wired into the compose service now.

    It used to be reported as degraded fidelity; the converter maps it onto the
    default service's healthcheck, so loading must be warning-free.
    """
    with (
        patch("inspect_harbor._harbor.task._load_local_path") as mock_load_local,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        task_path = Path("/some/healthcheck/task")
        mock_load_local.return_value = [task_path]
        task_mock = _make_harbor_task_mock(name="healthcheck-task", task_dir=task_path)
        task_mock.config.environment.healthcheck = HealthcheckConfig(
            command="test -f /ready"
        )
        mock_harbor_task.return_value = task_mock

        with caplog.at_level("WARNING", logger="inspect_harbor._harbor.task"):
            result = load_harbor_tasks(path="/some/healthcheck/task")

        assert len(result) == 1
        assert caplog.text == ""


def test_load_from_registry():
    """Test loading tasks from a registry dataset."""
    with (
        patch("inspect_harbor._harbor.task._load_from_registry") as mock_load_registry,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        # Setup mocks - _load_from_registry returns list of Path objects
        task_path = Path("/cache/registry/task")
        mock_load_registry.return_value = [task_path]

        mock_task = _make_harbor_task_mock(name="registry-task", task_dir=task_path)
        mock_harbor_task.return_value = mock_task

        # Execute
        result = load_harbor_tasks(dataset_name_version="test-dataset@1.0", n_tasks=5)

        # Assert
        assert len(result) == 1
        assert result[0] == mock_task
        mock_load_registry.assert_called_once_with(
            "test-dataset@1.0",
            None,  # registry_url
            None,  # registry_path
            None,  # dataset_task_names
            None,  # dataset_exclude_task_names
            5,  # n_tasks
            False,  # overwrite_cache default
        )
        mock_harbor_task.assert_called_once_with(
            task_dir=task_path, disable_verification=False
        )


def test_load_git_task_with_overwrite_cache():
    """Test loading a git task with overwrite_cache=True."""
    with (
        patch("inspect_harbor._harbor.task._load_git_task") as mock_load_git,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        # Setup mocks
        task_path = Path("/cache/downloaded/task")
        mock_load_git.return_value = [task_path]

        mock_task = _make_harbor_task_mock(name="git-task", task_dir=task_path)
        mock_harbor_task.return_value = mock_task

        # Execute with overwrite_cache=True
        result = load_harbor_tasks(
            path="task-name",
            task_git_url="https://github.com/org/repo",
            task_git_commit_id="abc123",
            overwrite_cache=True,
        )

        # Assert overwrite_cache is passed correctly
        assert len(result) == 1
        mock_load_git.assert_called_once_with(
            Path("task-name"),
            "https://github.com/org/repo",
            "abc123",
            True,  # overwrite_cache=True
        )


def test_load_registry_with_overwrite_cache():
    """Test loading a registry dataset with overwrite_cache=True."""
    with (
        patch("inspect_harbor._harbor.task._load_from_registry") as mock_load_registry,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        # Setup mocks
        task_path = Path("/cache/registry/task")
        mock_load_registry.return_value = [task_path]

        mock_task = _make_harbor_task_mock(name="registry-task", task_dir=task_path)
        mock_harbor_task.return_value = mock_task

        # Execute with overwrite_cache=True
        result = load_harbor_tasks(
            dataset_name_version="test-dataset@1.0",
            n_tasks=5,
            overwrite_cache=True,
        )

        # Assert overwrite_cache is passed correctly
        assert len(result) == 1
        mock_load_registry.assert_called_once_with(
            "test-dataset@1.0",
            None,  # registry_url
            None,  # registry_path
            None,  # dataset_task_names
            None,  # dataset_exclude_task_names
            5,  # n_tasks
            True,  # overwrite_cache=True
        )


@pytest.mark.parametrize(
    "kwargs,expected_match",
    [
        (
            {
                "path": "/some/path",
                "task_git_url": "https://github.com/org/repo",
                "dataset_name_version": "dataset@1.0",
            },
            "Cannot mix task, dataset, and package parameters",
        ),
        (
            {
                "task_git_url": "https://github.com/org/repo",
                "package_name": "harbor/hello-world",
            },
            "Cannot mix task, dataset, and package parameters",
        ),
        (
            {
                "dataset_name_version": "dataset@1.0",
                "package_name": "harbor/hello-world",
            },
            "Cannot mix task, dataset, and package parameters",
        ),
        (
            {
                "task_git_url": "https://github.com/org/repo",
                "dataset_name_version": "dataset@1.0",
                "package_name": "harbor/hello-world",
            },
            "Cannot mix task, dataset, and package parameters",
        ),
        (
            {"task_git_url": "https://github.com/org/repo"},
            "Task configuration with task_git_url requires path parameter",
        ),
        (
            {},
            "Must specify either path, task parameters, dataset parameters, or package parameters",
        ),
        (
            {"registry_url": "https://registry.example.com"},
            "Cannot specify registry_url, registry_path, dataset_task_names, or "
            "dataset_exclude_task_names without also specifying dataset_name_version or path",
        ),
        (
            {"path": "/some/task", "package_name": "harbor/hello-world"},
            "Cannot set both 'path' and a dataset source",
        ),
    ],
)
def test_load_harbor_tasks_validation_errors(
    kwargs: dict[str, Any], expected_match: str
) -> None:
    """Test validation errors for invalid parameter combinations."""
    with pytest.raises(ValueError, match=expected_match):
        load_harbor_tasks(**kwargs)


@pytest.mark.parametrize(
    "kwargs,expected_call_args",
    [
        # String path conversion
        (
            {"path": "/string/path"},
            (Path("/string/path"), None, None, None, False),
        ),
        # Disable verification
        (
            {"path": "/some/path", "disable_verification": True},
            (Path("/some/path"), None, None, None, True),
        ),
        # Dataset filtering
        (
            {
                "path": "/dataset",
                "dataset_task_names": ["task1", "task2"],
                "dataset_exclude_task_names": ["task3"],
                "n_tasks": 10,
            },
            (Path("/dataset"), ["task1", "task2"], ["task3"], 10, False),
        ),
    ],
)
def test_load_harbor_tasks_parameter_passing(
    kwargs: dict[str, Any],
    expected_call_args: tuple[
        Path, list[str] | None, list[str] | None, int | None, bool
    ],
) -> None:
    """Test that parameters are correctly passed to internal functions."""
    with (
        patch("inspect_harbor._harbor.task._load_local_path") as mock_load_local,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        task_path = Path("/mock/path")
        mock_load_local.return_value = [task_path]

        mock_task = _make_harbor_task_mock(name="test-task", task_dir=task_path)
        mock_harbor_task.return_value = mock_task

        load_harbor_tasks(**kwargs)

        mock_load_local.assert_called_once_with(*expected_call_args)


def test_harbor_task_integration():
    """Integration test: Load a real Harbor task and verify Task object."""
    # Load the test Harbor task fixture
    task_path = Path(__file__).parent / "fixtures" / "simple_task"
    assert task_path.exists(), f"Test fixture not found at {task_path}"

    # Call harbor() to load the task
    task = harbor(path=task_path)

    # Verify Task object properties
    assert task is not None
    assert hasattr(task, "dataset")
    assert hasattr(task, "solver")
    assert hasattr(task, "scorer")

    # Verify dataset has samples
    assert len(task.dataset) == 1

    # Verify sample structure
    sample = task.dataset[0]
    assert sample.id == "harbor-test/simple-task"
    assert sample.input is not None
    assert "Simple Addition Task" in sample.input or "2 + 2" in sample.input

    # Verify metadata
    assert sample.metadata is not None
    assert sample.metadata["task_name"] == "harbor-test/simple-task"
    assert "test_path" in sample.metadata

    assert sample.sandbox is not None
    service = sample.sandbox.config.services["main"]
    assert service.cpus is None
    assert service.mem_limit is None
    assert service.deploy is None
    assert service.network_mode == "none"


def test_disambiguate_sample_ids_no_collisions():
    """Unique names pass through unchanged."""
    t1 = Mock(spec=HarborTask)
    t1.name = "alpha"
    t1.task_dir = Path("/cache/a")
    t2 = Mock(spec=HarborTask)
    t2.name = "beta"
    t2.task_dir = Path("/cache/b")

    assert _disambiguate_sample_ids([t1, t2]) == ["alpha", "beta"]


def test_disambiguate_sample_ids_collisions_get_hash_suffix():
    """Tasks sharing a name get an ``@<hash>`` suffix derived from task_dir."""
    t1 = Mock(spec=HarborTask)
    t1.name = "shared"
    t1.task_dir = Path("/cache/one")
    t2 = Mock(spec=HarborTask)
    t2.name = "shared"
    t2.task_dir = Path("/cache/two")
    t3 = Mock(spec=HarborTask)
    t3.name = "unique"
    t3.task_dir = Path("/cache/three")

    ids = _disambiguate_sample_ids([t1, t2, t3])
    # Unique name unchanged; colliding ones disambiguated and distinct.
    assert ids[2] == "unique"
    assert ids[0].startswith("shared@") and ids[1].startswith("shared@")
    assert ids[0] != ids[1]
    # Suffix shape: 8-hex-char content hash.
    assert len(ids[0].split("@", 1)[1]) == 8


async def test_load_harbor_tasks_inside_running_event_loop():
    """Sync API must bridge correctly when invoked from a running event loop.

    Covers the Jupyter / FastAPI lifespan / ``async def`` user-script case.
    """
    task_path = Path(__file__).parent / "fixtures" / "simple_task"
    assert task_path.exists()

    tasks = load_harbor_tasks(path=task_path)

    assert len(tasks) == 1
    assert tasks[0].name == "harbor-test/simple-task"


def test_harbor_task_with_overrides():
    """Integration test: Verify override parameters are applied to sample environment."""
    # Load the test Harbor task fixture
    task_path = Path(__file__).parent / "fixtures" / "simple_task"
    assert task_path.exists(), f"Test fixture not found at {task_path}"

    # Call harbor() with override parameters
    task = harbor(
        path=task_path,
        override_cpus=8,
        override_memory_mb=16384,
        override_gpus=2,
    )

    # Verify Task object created
    assert task is not None
    assert len(task.dataset) == 1

    # Get the sample and verify sandbox config
    sample = task.dataset[0]
    assert sample.sandbox is not None

    # Verify compose config has overridden values
    compose_config = sample.sandbox.config
    assert compose_config.services is not None
    assert "main" in compose_config.services

    service = compose_config.services["main"]

    # Verify overrides were applied
    assert service.cpus == 8
    assert service.mem_limit == "16384m"
    assert service.deploy is not None
    assert service.deploy.resources is not None
    assert service.deploy.resources.reservations is not None
    assert service.deploy.resources.reservations.devices is not None
    assert len(service.deploy.resources.reservations.devices) == 1
    device = service.deploy.resources.reservations.devices[0]
    assert device.count == 2


@pytest.mark.parametrize(
    "kwargs,expected_call",
    [
        (
            dict(
                package_ref="3",
                dataset_task_names=["acme/b*"],
                dataset_exclude_task_names=["acme/bad"],
                n_tasks=4,
            ),
            ("acme/bench", "3", ["acme/b*"], ["acme/bad"], 4, False),
        ),
        # ``inspect eval -T dataset_task_names=foo`` arrives as a bare string.
        (
            dict(dataset_task_names="acme/b*", dataset_exclude_task_names="acme/bad"),
            ("acme/bench", "latest", ["acme/b*"], ["acme/bad"], None, False),
        ),
    ],
)
def test_hub_dataset_filters_forwarded(
    kwargs: dict[str, Any], expected_call: tuple[Any, ...]
) -> None:
    """Task filters apply to hub packages, as the generated task functions rely on."""
    with (
        patch("inspect_harbor._harbor.task._load_from_package") as mock_load_package,
        patch("inspect_harbor._harbor.task.HarborTask") as mock_harbor_task,
    ):
        mock_load_package.return_value = [Path("/cache/x")]
        mock_harbor_task.return_value = _make_harbor_task_mock(
            task_dir=Path("/cache/x")
        )
        load_harbor_tasks(package_name="acme/bench", **kwargs)
        mock_load_package.assert_called_once_with(*expected_call)


@pytest.mark.parametrize(
    "kwargs,match",
    [
        (dict(dataset_task_names=["x"]), "dataset_task_names.*without also"),
        (
            dict(dataset_exclude_task_names=["x"]),
            "dataset_exclude_task_names.*without also",
        ),
        (
            dict(path="task", task_git_url="https://github.com/org/repo", n_tasks=1),
            "single git task",
        ),
    ],
)
def test_dataset_filter_misuse_raises(kwargs: dict[str, Any], match: str) -> None:
    """Filters need a dataset to apply to; a single git task has nothing to filter."""
    with pytest.raises(ValueError, match=match):
        load_harbor_tasks(**kwargs)


def test_broken_single_task_dir_raises_instead_of_empty_dataset(
    tmp_path: Path,
) -> None:
    """A directory with a bad task.toml is a broken task, not an empty dataset."""
    task_dir = tmp_path / "task"
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "task.toml").write_text("[environment\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid TOML"):
        load_harbor_tasks(path=task_dir)


def test_empty_hub_dataset_is_an_error():
    """A dataset with no tasks fails like Harbor instead of yielding zero samples."""
    metadata = Mock(task_refs=[], dataset_version_id="dv")
    with (
        patch(
            "inspect_harbor._harbor.task.HubClient",
            return_value=Mock(aclose=AsyncMock(), record_dataset_download=AsyncMock()),
        ),
        patch(
            "inspect_harbor._harbor.task.resolve_hub_dataset",
            new=AsyncMock(return_value=metadata),
        ),
        pytest.raises(ValueError, match="has no tasks"),
    ):
        load_harbor_tasks(package_name="acme/empty")


def _separate_task(tmp_path: Path, shape: str) -> Path:
    """A separate-mode task with one shape inspect_harbor does not run."""
    task_dir = make_separate_task(
        tmp_path,
        toml='[[verifier.collect]]\ncommand = "dump"\nservice = "database"\n'
        if shape == "sidecar"
        else "",
    )
    if shape == "compose":
        (task_dir / "environment" / "docker-compose.yaml").write_text(
            "services:\n  main:\n    build: .\n",
            encoding="utf-8",
        )
    if shape == "relative-artifact":
        toml = (task_dir / "task.toml").read_text(encoding="utf-8")
        (task_dir / "task.toml").write_text(
            toml.replace('["/app"]', '["out"]'), encoding="utf-8"
        )
    return task_dir


@pytest.mark.parametrize(
    ("shape", "sandbox_env_name", "reason"),
    [
        ("sidecar", "docker", REFUSAL_SIDECAR_EVIDENCE),
        ("compose", "docker", REFUSAL_VERIFIER_COMPOSE),
        ("relative-artifact", "docker", REFUSAL_RELATIVE_ARTIFACT),
        ("supported", "local", "not supported on the 'local' sandbox provider"),
    ],
)
def test_separate_verifier_that_cannot_run_is_refused_at_load(
    tmp_path: Path, shape: str, sandbox_env_name: str, reason: str
) -> None:
    """Each unsupported shape raises the named error with its own reason."""
    task_dir = _separate_task(tmp_path, shape)

    with pytest.raises(UnsupportedTaskFeatureError) as exc_info:
        harbor(path=task_dir, sandbox_env_name=sandbox_env_name)

    [refusal] = exc_info.value.reasons
    assert reason in refusal and "separate-task" in refusal


def test_build_directory_that_cannot_be_tagged_is_refused_at_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verifier image that cannot be tagged is a refusal with the reason."""
    task_dir = make_separate_task(tmp_path, toml="[verifier.environment]\n")
    (task_dir / "tests" / "Dockerfile").write_text(
        "FROM python:3.12\n", encoding="utf-8"
    )

    def unreadable(build_dir: Path, *args: Any, **kwargs: Any) -> str:
        raise PermissionError(13, "Permission denied", str(build_dir / "Dockerfile"))

    monkeypatch.setattr(
        "inspect_harbor._harbor.verifier_plan.content_image_tag", unreadable
    )

    with pytest.raises(UnsupportedTaskFeatureError) as exc_info:
        harbor(path=task_dir)

    [refusal] = exc_info.value.reasons
    assert REFUSAL_UNREADABLE_BUILD_DIR + ": " in refusal
    assert "Permission denied" in refusal and "separate-task" in refusal


@pytest.mark.parametrize(
    ("sandbox_env_name", "warned"), [("modal", True), ("docker", False)]
)
def test_hardening_a_provider_does_not_apply_is_warned_about(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    sandbox_env_name: str,
    warned: bool,
) -> None:
    """Container hardening from the verifier's compose file is Docker's only."""
    task_dir = make_separate_task(tmp_path, toml="[verifier.environment]\n")
    (task_dir / "tests" / "Dockerfile").write_text(
        "FROM python:3.12\n", encoding="utf-8"
    )
    (task_dir / "tests" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    init: true\n    pids_limit: 64\n"
        "    cap_drop: [ALL]\n    security_opt: []\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING):
        harbor(path=task_dir, sandbox_env_name=sandbox_env_name)

    message = "does not apply these container settings"
    assert (message in caplog.text) is warned
    if warned:
        # Every setting that is set; an empty list sets nothing.
        assert "separate-task (pids_limit, cap_drop)\n" in caplog.text


@pytest.mark.parametrize(
    ("sandbox_env_name", "user", "cap_drop", "refused"),
    [
        pytest.param("docker", "nobody", "[ALL]", True, id="all-dropped"),
        pytest.param("docker", "1000:1000", "[cap_chown]", True, id="chown-dropped"),
        pytest.param("docker", "nobody", "[NET_RAW]", False, id="chown-kept"),
        pytest.param("docker", "root", "[ALL]", False, id="root-user"),
        pytest.param("docker", "0:0", "[ALL]", False, id="root-by-number"),
        pytest.param("docker", None, "[ALL]", False, id="no-user"),
        pytest.param("daytona", "nobody", "[ALL]", False, id="not-applied-there"),
    ],
)
def test_verifier_that_could_not_be_given_its_artifacts_is_refused(
    tmp_path: Path,
    sandbox_env_name: str,
    user: str | None,
    cap_drop: str,
    refused: bool,
) -> None:
    """Without the CHOWN capability root cannot hand files to the verifier user."""
    task_dir = make_separate_task(
        tmp_path,
        toml=(f'user = "{user}"\n' if user else "") + "[verifier.environment]\n",
    )
    (task_dir / "tests" / "Dockerfile").write_text(
        "FROM python:3.12\n", encoding="utf-8"
    )
    (task_dir / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  main:\n    cap_drop: {cap_drop}\n", encoding="utf-8"
    )

    if refused:
        with pytest.raises(UnsupportedTaskFeatureError, match="drops the CHOWN"):
            harbor(path=task_dir, sandbox_env_name=sandbox_env_name)
    else:
        harbor(path=task_dir, sandbox_env_name=sandbox_env_name)


def test_separate_verifier_network_policy_is_not_reported_as_unapplied(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A separate verifier starts with its policy, so loading does not say otherwise."""
    task_dir = make_separate_task(tmp_path, toml='network_mode = "no-network"\n')
    (task_dir / "tests" / "Dockerfile").write_text(
        "FROM python:3.12\n", encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING):
        task = harbor(path=task_dir)

    plan = (task.dataset[0].metadata or {})[VERIFIER_PLAN_METADATA_KEY]
    assert plan["network"] == "none"
    assert "per-phase network" not in caplog.text


@pytest.mark.parametrize("cap", ["max_artifact_bytes", "max_artifact_members"])
@pytest.mark.parametrize("value", [600.0, "5e8", True, 0, -1])
def test_artifact_cap_must_be_a_positive_whole_number(
    tmp_path: Path, cap: str, value: Any
) -> None:
    """A cap the transfer could not apply is refused at load."""
    with pytest.raises(ValueError, match=f"{cap} must be a positive"):
        harbor(path=make_task(tmp_path), **{cap: value})


@pytest.mark.parametrize(
    ("sandbox_env_name", "services", "refused"),
    [
        pytest.param("daytona", 2, True, id="daytona-multi-service"),
        pytest.param("daytona", 1, False, id="daytona-single-service"),
        pytest.param("docker", 2, False, id="docker-multi-service"),
    ],
)
def test_separate_verifier_beside_services_is_refused_where_it_cannot_start(
    tmp_path: Path, sandbox_env_name: str, services: int, refused: bool
) -> None:
    """Refused at load, not after the agent has run, where scoring would fail."""
    # The verifier has an image of its own; the agent's environment is compose.
    task_dir = make_separate_task(
        tmp_path, toml='[verifier.environment]\ndocker_image = "grader:1"\n'
    )
    compose = "services:\n  main:\n    build: .\n"
    if services == 2:
        compose += "  database:\n    image: postgres:16\n"
    (task_dir / "environment" / "docker-compose.yaml").write_text(
        compose, encoding="utf-8"
    )

    if not refused:
        harbor(path=task_dir, sandbox_env_name=sandbox_env_name)
        return
    with pytest.raises(UnsupportedTaskFeatureError) as exc_info:
        harbor(path=task_dir, sandbox_env_name=sandbox_env_name)
    [refusal] = exc_info.value.reasons
    assert "more than one compose service" in refusal and "'daytona'" in refusal
    assert "separate-task" in refusal


@pytest.mark.parametrize(
    ("host_variable", "opt_in", "refused"),
    [
        pytest.param(True, None, True, id="host-variable"),
        pytest.param(True, "true", True, id="host-variable-wrong-opt-in"),
        pytest.param(True, "1", False, id="host-variable-opted-in"),
        pytest.param(False, None, False, id="no-host-variable"),
    ],
)
def test_unenforced_allowlist_with_host_variables_needs_an_opt_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    host_variable: bool,
    opt_in: str | None,
    refused: bool,
) -> None:
    """An allowlist is not enforced, so keys are only sent with the evaluator's say."""
    monkeypatch.delenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR, raising=False)
    if opt_in is not None:
        monkeypatch.setenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR, opt_in)
    task_dir = make_separate_task(
        tmp_path,
        toml='network_mode = "allowlist"\nallowed_hosts = ["api.example.com"]\n'
        + (
            '[verifier.env]\nJUDGE_KEY = "${HOST_JUDGE_KEY}"\n' if host_variable else ""
        ),
    )

    with caplog.at_level("WARNING", logger="inspect_harbor._harbor.task"):
        if refused:
            with pytest.raises(UnsupportedTaskFeatureError) as exc_info:
                harbor(path=task_dir, host_env_allow="HOST_JUDGE_KEY")
            [refusal] = exc_info.value.reasons
            assert REFUSAL_UNENFORCED_ALLOWLIST in refusal
            assert "host variables: HOST_JUDGE_KEY" in refusal
        else:
            harbor(path=task_dir, host_env_allow="HOST_JUDGE_KEY")
            assert re.search(
                r"allowlist cannot be enforced.*\n.*separate-task "
                r"\(allowed hosts: api.example.com\)",
                caplog.text,
            )


@pytest.mark.parametrize("table", ["verifier.env", "verifier.environment.env"])
@pytest.mark.parametrize("named", [False, True])
def test_unenforced_allowlist_counts_only_host_variables_that_were_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    table: str,
    named: bool,
) -> None:
    """A variable ``host_env_allow`` does not name is never read from the host."""
    monkeypatch.delenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR, raising=False)
    task_dir = make_separate_task(
        tmp_path,
        toml='network_mode = "allowlist"\nallowed_hosts = ["api.example.com"]\n'
        f'[{table}]\nJUDGE_MODEL = "${{JUDGE_MODEL:-gpt-4}}"\n',
    )

    with caplog.at_level("WARNING", logger="inspect_harbor._harbor.task"):
        if named:
            with pytest.raises(UnsupportedTaskFeatureError) as exc_info:
                harbor(path=task_dir, host_env_allow="JUDGE_MODEL")
            [refusal] = exc_info.value.reasons
            assert REFUSAL_UNENFORCED_ALLOWLIST in refusal
            assert "host variables: JUDGE_MODEL" in refusal
        else:
            harbor(path=task_dir)
            assert re.search(
                r"allowlist cannot be enforced.*\n.*separate-task "
                r"\(allowed hosts: api.example.com\)",
                caplog.text,
            )


def test_missing_inspect_internals_are_reported_when_a_separate_verifier_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Said at load, not after the agent has run; other tasks do not need them."""
    monkeypatch.delattr(SandboxEnvironmentProxy, "no_events")

    with pytest.raises(InspectInternalsError, match="no_events"):
        harbor(path=make_separate_task(tmp_path))

    harbor(path=make_task(tmp_path))


def test_artifacts_that_are_not_moved_are_listed_at_load(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An entry the verifier will not receive is named before the agent runs."""
    task_dir = make_separate_task(tmp_path)
    toml = (task_dir / "task.toml").read_text(encoding="utf-8")
    (task_dir / "task.toml").write_text(
        toml.replace('["/app"]', '["/app", "/app/answer.txt", "/tests/out"]'),
        encoding="utf-8",
    )

    with caplog.at_level("WARNING", logger="inspect_harbor._harbor.task"):
        harbor(path=task_dir)

    assert (
        "Artifacts that are not moved to the separate verifier:\n"
        "  - separate-task: /tests/out "
    ) in caplog.text
    # An entry inside one that is moved arrives with it.
    assert "/app/answer.txt" not in caplog.text


@pytest.mark.parametrize("keep", [True, False])
def test_keeping_verifier_sandboxes_warns_at_load(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, keep: bool
) -> None:
    """Keeping is opt-in, and says what it leaves behind."""
    task_dir = make_separate_task(tmp_path)

    with caplog.at_level("WARNING", logger="inspect_harbor._harbor.task"):
        harbor(path=task_dir, keep_verifier_sandbox=keep)

    assert ("every scoring call leaves its verifier sandbox" in caplog.text) is keep

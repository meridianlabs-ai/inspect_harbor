"""Tests for Harbor to Inspect AI converters."""

import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import Mock, mock_open, patch

import pytest
import yaml
from inspect_ai.dataset import Sample
from inspect_ai.util import ComposeBuild, ComposeConfig, SandboxEnvironmentSpec
from inspect_ai.util._sandbox.compose import ComposeDeviceReservation
from inspect_harbor._harbor.converters import (
    _expand_compose_vars,
    harbor_task_to_sample,
    harbor_to_compose_config,
)
from inspect_harbor._harbor.models import (
    AgentConfig,
    EnvironmentConfig,
    HealthcheckConfig,
    NetworkMode,
    TaskConfig,
    VerifierConfig,
)
from inspect_harbor._harbor.paths import (
    environment_content_hash,
    sanitize_docker_image_name,
)
from inspect_harbor._harbor.task_dir import HarborTask


def _hb(mock_task: Any, service: str | None = None) -> str:
    """The ``hb__<environment hash>`` tag the converter should give ``mock_task``."""
    docker_image = mock_task.config.environment.docker_image
    digest = environment_content_hash(
        Path(mock_task.paths.environment_dir),
        docker_image=docker_image if isinstance(docker_image, str) else None,
    )
    return sanitize_docker_image_name(
        f"hb__{digest}" + (f"__{service}" if service else "")
    )


def test_harbor_to_compose_config_with_existing_compose_yaml():
    """Test converting Harbor task with existing docker-compose.yaml file."""
    # Setup mock Harbor task
    mock_task = Mock()
    mock_task.config.environment.docker_image = None
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.docker_image = None
    mock_env_config.env = {}
    mock_env_config.cpus = 2.0
    mock_env_config.memory_mb = 4096
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_env_config.network_mode = "public"
    mock_task.config.environment = mock_env_config

    # Mock docker-compose.yaml content (without version field as ComposeConfig doesn't accept it)
    compose_yaml_content = """
services:
  default:
    image: python:3.11
    command: tail -f /dev/null
"""

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=compose_yaml_content)),
    ):
        # docker-compose.yaml exists, Dockerfile does not
        mock_exists.side_effect = lambda: True

        result = harbor_to_compose_config(mock_task)

        assert isinstance(result, ComposeConfig)
        assert result.services is not None
        assert len(result.services) == 1
        assert "default" in result.services

        service = result.services["default"]
        assert service.cpus == 2.0
        # 6GB minimum is applied (config has 4096m which is below minimum)
        assert service.mem_limit == "6144m"
        assert service.network_mode is None


def test_harbor_to_compose_config_with_dockerfile():
    """Test converting Harbor task with Dockerfile (programmatic build)."""
    # Setup mock Harbor task
    mock_task = Mock()
    mock_task.name = "my-task"
    mock_paths = Mock()
    # Resolved, as a loaded task's directory is: on a Windows host that
    # gives it a drive letter.
    mock_paths.environment_dir = Path("/task/environment").resolve()
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = None
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    def exists_side_effect(self: Path) -> bool:
        # docker-compose.yaml does not exist, Dockerfile exists
        return str(self).endswith("Dockerfile")

    with patch("pathlib.Path.exists", exists_side_effect):
        result = harbor_to_compose_config(mock_task)

        assert isinstance(result, ComposeConfig)
        assert result.services is not None
        assert "main" in result.services

        service = result.services["main"]
        assert service.build is not None
        assert isinstance(service.build, ComposeBuild)
        assert service.build.context == str(mock_paths.environment_dir)
        # Built image is given a stable, task-derived tag so subsequent
        # runs can reuse it instead of rebuilding.
        assert service.image == _hb(mock_task)
        assert service.cpus == 1.0
        # 6GB minimum is applied (config has 2048m which is below minimum)
        assert service.mem_limit == "6144m"
        assert service.command == ["sh", "-c", "sleep infinity"]
        assert service.init is True
        assert service.x_default is True
        assert service.network_mode == "bridge"


def test_harbor_to_compose_config_dockerfile_image_tag_is_deterministic():
    """Dockerfile-only path stamps the build with a stable ``hb__<env hash>`` tag.

    Regression test for cache misses on repeat runs: without an explicit
    ``image:``, Compose tags the build as ``<project>-<service>`` and
    ``compose_cleanup_images`` deletes it on shutdown (the project name
    carries a random suffix and the cleanup loop targets that prefix).
    A stable tag both survives cleanup and lets Docker reuse the image
    across runs.
    """
    mock_task = Mock()
    # Task name with characters that must be sanitized for a Docker tag
    # (slash, uppercase) so we lock in the sanitization behavior too.
    mock_task.name = "swe-bench/Django__django-12406"
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 6144
    mock_env_config.docker_image = None
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    def exists_side_effect(self: Path) -> bool:
        return str(self).endswith("Dockerfile")

    with patch("pathlib.Path.exists", exists_side_effect):
        first = harbor_to_compose_config(mock_task)
        second = harbor_to_compose_config(mock_task)

    # Same task -> same tag across invocations (this is the whole point).
    assert first.services["main"].image == second.services["main"].image
    # Sanitized: lowercased, '/' replaced with '-'.
    assert first.services["main"].image == _hb(mock_task)
    # And we're still building from the Dockerfile.
    assert isinstance(first.services["main"].build, ComposeBuild)


def test_harbor_to_compose_config_dockerfile_path_injects_task_env(
    monkeypatch: pytest.MonkeyPatch,
):
    """No-compose-yaml branch resolves allowed ``[environment].env`` host refs.

    Mirrors harbor's ``_maybe_resolve_task_env``: ``${VAR}`` is baked in from
    the host now (so it reaches remote DinD providers), ``${VAR:-default}``
    falls back, and literals pass through.
    """
    monkeypatch.setenv("OPENAI_API_KEY", "sk-resolved")
    mock_task = Mock()
    mock_task.name = "env-injection-task"
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {
        "OPENAI_API_KEY": "${OPENAI_API_KEY}",
        "MODEL": "${UNSET_MODEL:-gpt-5}",
        "LOG_LEVEL": "INFO",
    }
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = None
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    def exists_side_effect(self: Path) -> bool:
        return str(self).endswith("Dockerfile")

    with patch("pathlib.Path.exists", exists_side_effect):
        result = harbor_to_compose_config(
            mock_task, host_env_allow=frozenset({"OPENAI_API_KEY", "UNSET_MODEL"})
        )

    service = result.services["main"]
    assert service.environment == {
        "OPENAI_API_KEY": "sk-resolved",
        "MODEL": "gpt-5",
        "LOG_LEVEL": "INFO",
    }


def test_harbor_to_compose_config_dockerfile_path_missing_env_var_raises(
    monkeypatch: pytest.MonkeyPatch,
):
    """A required, allowed host var with no default fails fast (matches harbor)."""
    monkeypatch.delenv("MISSING_SECRET", raising=False)
    mock_task = Mock()
    mock_task.name = "env-injection-task"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/task/environment")

    mock_env_config = Mock()
    mock_env_config.env = {"API_KEY": "${MISSING_SECRET}"}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = None
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    def exists_side_effect(self: Path) -> bool:
        return str(self).endswith("Dockerfile")

    with patch("pathlib.Path.exists", exists_side_effect):
        with pytest.raises(ValueError, match="MISSING_SECRET"):
            harbor_to_compose_config(
                mock_task, host_env_allow=frozenset({"MISSING_SECRET"})
            )


def test_harbor_to_compose_config_with_prebuilt_image():
    """Test converting Harbor task with pre-built docker_image."""
    # Setup mock Harbor task
    mock_task = Mock()
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1.5
    mock_env_config.memory_mb = 3072
    mock_env_config.docker_image = "my-custom-image:latest"
    mock_env_config.network_mode = "no-network"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

        assert isinstance(result, ComposeConfig)
        assert result.services is not None
        assert "main" in result.services

        service = result.services["main"]
        assert service.image == "my-custom-image:latest"
        assert service.build is None
        assert service.cpus == 1.5
        # 6GB minimum is applied (config has 3072m which is below minimum)
        assert service.mem_limit == "6144m"
        assert service.network_mode == "none"


def test_harbor_to_compose_config_custom_resource_limits():
    """Test resource limits (cpus, memory_mb) are correctly applied."""
    # Setup mock Harbor task
    mock_task = Mock()
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 4.0
    mock_env_config.memory_mb = 8192
    mock_env_config.docker_image = "ubuntu:latest"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

        service = result.services["main"]
        assert service.cpus == 4.0
        assert service.mem_limit == "8192m"


def test_harbor_to_compose_config_omitted_resources_impose_no_limits():
    """Omitted resource fields impose no limit, mirroring Harbor >=0.17.

    Harbor >=0.17 leaves ``cpus``/``memory_mb``/``gpus`` as ``None`` when
    task.toml omits them and applies no limit in its docker provider. We do
    the same: no ``cpus``, no ``mem_limit``, and no GPU ``deploy`` on the
    service. Uses a real ``EnvironmentConfig`` so the test tracks the schema.
    """
    mock_task = Mock()
    mock_task.name = "omitted-resources-task"
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    env_config = EnvironmentConfig(docker_image="ubuntu:latest")
    assert env_config.cpus is None
    assert env_config.memory_mb is None
    assert env_config.gpus is None
    mock_task.config.environment = env_config

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

        service = result.services["main"]
        assert service.cpus is None
        assert service.mem_limit is None
        assert service.deploy is None
        assert service.network_mode == "bridge"


def test_harbor_to_compose_config_omitted_resources_compose_yaml_defaults():
    """Omitted resources: ``${CPUS}``/``${MEMORY}`` use the compose file's defaults.

    No limit is imposed on the service, and — mirroring Harbor — an unset
    resource leaves the env var unset (rather than crashing on None), so a
    ``${CPUS:-N}`` reference falls back to its own default.
    """
    mock_task = Mock()
    mock_task.name = "omitted-resources-task"
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths
    mock_task.config.environment = EnvironmentConfig()
    mock_task.config.verifier.env = {}

    compose_yaml_content = """
services:
  default:
    image: python:3.11
    environment:
      CPU_COUNT: "${CPUS:-4}"
      MEM: "${MEMORY:-2G}"
"""

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=compose_yaml_content)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(mock_task)

    service = result.services["default"]
    assert service.cpus is None
    assert service.mem_limit is None
    assert service.environment == {"CPU_COUNT": "4", "MEM": "2G"}


def test_harbor_to_compose_config_compose_yaml_no_network_respects_explicit_network_mode():
    """A service's own ``network_mode`` survives ``no-network``.

    Harbor only routes services without their own ``network_mode``/``networks``
    through its egress control; task-authored networking is respected.
    """
    mock_task = Mock()
    mock_task.config.environment.docker_image = None
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.docker_image = None
    mock_env_config.env = {}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_env_config.network_mode = "no-network"
    mock_task.config.environment = mock_env_config

    compose_yaml_content = """
services:
  default:
    image: python:3.11
    network_mode: bridge
"""

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=compose_yaml_content)),
    ):
        mock_exists.side_effect = lambda: True

        result = harbor_to_compose_config(mock_task)

        service = result.services["default"]
        assert service.network_mode == "bridge"


def test_harbor_to_compose_config_compose_yaml_preserves_custom_network_mode():
    """Test that compose file's network_mode is preserved when network_mode='public'."""
    mock_task = Mock()
    mock_task.config.environment.docker_image = None
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.docker_image = None
    mock_env_config.env = {}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_env_config.network_mode = "public"
    mock_task.config.environment = mock_env_config

    compose_yaml_content = """
services:
  default:
    image: python:3.11
    network_mode: host
"""

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=compose_yaml_content)),
    ):
        mock_exists.side_effect = lambda: True

        result = harbor_to_compose_config(
            mock_task, compose_allow=frozenset({"host-namespaces"})
        )

        service = result.services["default"]
        assert service.network_mode == "host"


def test_harbor_to_compose_config_compose_yaml_no_network_mode_left_unset():
    """Test that compose file without network_mode is left unset when network_mode='public'.

    This preserves Docker Compose's default project network with inter-service DNS,
    matching Harbor's behavior of not touching network_mode when the network is allowed.
    """
    mock_task = Mock()
    mock_task.config.environment.docker_image = None
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.docker_image = None
    mock_env_config.env = {}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_env_config.network_mode = "public"
    mock_task.config.environment = mock_env_config

    compose_yaml_content = """
services:
  default:
    image: python:3.11
"""

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=compose_yaml_content)),
    ):
        mock_exists.side_effect = lambda: True

        result = harbor_to_compose_config(mock_task)

        service = result.services["default"]
        assert service.network_mode is None


def test_harbor_to_compose_config_network_mode_field_no_network():
    """``network_mode='no-network'`` isolates services (Dockerfile branch)."""
    mock_task = Mock()
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/task/environment")

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = "ubuntu:latest"
    mock_env_config.network_mode = "no-network"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)
        assert result.services["main"].network_mode == "none"


@pytest.mark.parametrize("network_mode", ["public", "allowlist"])
def test_harbor_to_compose_config_network_mode_field_allows_network(
    network_mode: str,
):
    """``public``/``allowlist`` allow the network (bridge).

    ``allowlist`` is treated like ``public`` (binary network model); the
    loader emits a degraded-fidelity warning for it separately.
    """
    mock_task = Mock()
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/task/environment")

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = "ubuntu:latest"
    mock_env_config.network_mode = network_mode
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)
        assert result.services["main"].network_mode == "bridge"


def test_harbor_to_compose_config_deprecated_allow_internet_isolated():
    """A legacy ``allow_internet = false`` task.toml ends up network-isolated.

    Harbor's ``TaskConfig`` validator migrates the deprecated boolean to
    ``network_mode = no-network`` (and clears the boolean), so no special
    handling is needed on our side. Uses a real ``TaskConfig`` (not a Mock) to
    exercise that migration end to end.
    """
    config = TaskConfig.from_toml(
        '[environment]\ndocker_image = "ubuntu:latest"\nallow_internet = false\n'
    )
    assert config.environment.network_mode == NetworkMode.NO_NETWORK
    assert config.environment.allow_internet is None

    mock_task = Mock()
    mock_task.name = "legacy-task"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/task/environment")
    mock_task.config.environment = config.environment

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)
        assert result.services["main"].network_mode == "none"


# A kumo-style compose: per-service ``networks:`` plus a top-level network.
# ``network_mode`` and ``networks`` are mutually exclusive in compose.
EXPLICIT_NETWORKS_YAML = """\
services:
  main:
    image: ${MAIN_IMAGE_NAME}
    networks:
      - internal
  verifier:
    image: python:3.11
    networks:
      - internal
networks:
  internal:
    driver: bridge
"""


def test_compose_yaml_explicit_networks_not_clobbered_by_network_mode():
    """Explicit ``networks:`` are never clobbered with ``network_mode``.

    Reproduces the kumo/* failure where docker compose rejected the project
    with "service X declares mutually exclusive network_mode and networks".
    ``network_mode='public'`` means isolation isn't even requested, so no
    ``network_mode`` may be forced onto services with explicit ``networks:``.
    """
    mock_task = Mock()
    mock_task.name = "kumo-style-task"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/task/environment")
    mock_task.config.environment = Mock()
    mock_task.config.environment.docker_image = None
    mock_task.config.environment.cpus = 4
    mock_task.config.environment.memory_mb = 8192
    mock_task.config.environment.gpus = 0
    mock_task.config.environment.gpu_types = None
    mock_task.config.environment.healthcheck = None
    mock_task.config.environment.env = {}
    mock_task.config.environment.network_mode = "public"
    mock_task.config.verifier.env = {}

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=EXPLICIT_NETWORKS_YAML)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(mock_task)

    # Explicit networks are preserved; no mutually-exclusive network_mode added.
    for svc in result.services.values():
        assert svc.networks == ["internal"]
        assert svc.network_mode is None


def test_compose_yaml_no_network_leaves_explicit_networks_alone():
    """No-network isolation leaves a service's explicit ``networks:`` intact.

    User-defined networks already isolate the service from the host, so we
    leave author intent untouched rather than add a mutually-exclusive
    ``network_mode`` that produces an invalid compose project.
    """
    mock_task = Mock()
    mock_task.name = "kumo-style-task"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/task/environment")
    mock_task.config.environment = Mock()
    mock_task.config.environment.docker_image = None
    mock_task.config.environment.cpus = 4
    mock_task.config.environment.memory_mb = 8192
    mock_task.config.environment.gpus = 0
    mock_task.config.environment.gpu_types = None
    mock_task.config.environment.healthcheck = None
    mock_task.config.environment.env = {}
    mock_task.config.environment.network_mode = "no-network"
    mock_task.config.verifier.env = {}

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=EXPLICIT_NETWORKS_YAML)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(mock_task)

    for svc in result.services.values():
        assert svc.networks == ["internal"]
        assert svc.network_mode is None


def test_compose_yaml_no_network_still_isolates_services_without_networks():
    """No-network services without explicit ``networks:`` still get ``none``.

    The isolation path must not regress for the common multi-service case.
    """
    mock_task = _make_multi_service_task(network_mode="no-network")

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=MULTI_SERVICE_YAML)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(mock_task)

    assert result.services["main"].network_mode == "none"
    assert result.services["helper"].network_mode == "none"


def test_compose_yaml_no_network_isolates_service_with_empty_network_mode(
    tmp_path: Path,
):
    """An empty ``network_mode`` is not networking of the service's own.

    Compose drops an empty mode, and the service joins the project's default
    network when the project has one, so under ``no-network`` it is isolated
    like a service with none.
    """
    compose_yaml = (
        'services:\n  main:\n    image: ${MAIN_IMAGE_NAME}\n    network_mode: ""\n'
    )
    mock_task = _write_compose_task(tmp_path, compose_yaml)
    mock_task.config.environment.network_mode = "no-network"

    result = harbor_to_compose_config(mock_task)

    assert result.services["main"].network_mode == "none"


@pytest.mark.parametrize(
    "written,expected",
    [
        # Still holds a reference after the converter's expansion: isolated.
        ("${UNSET_NETWORK_MODE}", "none"),
        ("$UNSET_NETWORK_MODE", "none"),
        ("${UNSET_NETWORK_MODE-}", "none"),
        ("${UNSET_NETWORK_MODE-bridge}", "none"),
        ("$SET_NETWORK_MODE", "none"),
        ("service:${UNSET_NETWORK_MODE}", "none"),
        # Resolved by the converter: the service's own mode, kept.
        ("${SET_NETWORK_MODE}", "bridge"),
        ("${UNSET_NETWORK_MODE:-bridge}", "bridge"),
        # Resolved to nothing: the empty case above.
        ("${UNSET_NETWORK_MODE:-}", "none"),
    ],
)
def test_compose_yaml_no_network_isolates_service_with_unresolved_network_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: str, expected: str
):
    """A ``network_mode`` the converter could not resolve is not a declared one.

    What the reference stands for is known only once Compose substitutes it,
    so under ``no-network`` the service is isolated like one with an empty
    mode.
    """
    monkeypatch.delenv("UNSET_NETWORK_MODE", raising=False)
    monkeypatch.setenv("SET_NETWORK_MODE", "bridge")
    compose_yaml = f'services:\n  main:\n    image: ${{MAIN_IMAGE_NAME}}\n    network_mode: "{written}"\n'
    mock_task = _write_compose_task(tmp_path, compose_yaml)
    mock_task.config.environment.network_mode = "no-network"

    result = harbor_to_compose_config(
        mock_task,
        compose_allow=frozenset({"host-namespaces"}),
        host_env_allow=frozenset({"UNSET_NETWORK_MODE", "SET_NETWORK_MODE"}),
    )

    assert result.services["main"].network_mode == expected


def test_compose_yaml_public_leaves_unresolved_network_mode_as_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Only ``no-network`` replaces an unresolved ``network_mode``."""
    monkeypatch.delenv("UNSET_NETWORK_MODE", raising=False)
    compose_yaml = (
        "services:\n  main:\n    image: ${MAIN_IMAGE_NAME}\n"
        '    network_mode: "${UNSET_NETWORK_MODE}"\n'
    )
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    result = harbor_to_compose_config(
        mock_task,
        compose_allow=frozenset({"host-namespaces"}),
        host_env_allow=frozenset({"UNSET_NETWORK_MODE"}),
    )

    assert result.services["main"].network_mode == "${UNSET_NETWORK_MODE}"


def test_harbor_task_to_sample_metadata_preserved():
    """Test Harbor task to Sample conversion with all metadata preserved."""
    # Setup mock Harbor task
    mock_task = Mock()
    mock_task.name = "test-task"
    mock_task.instruction = "Complete this coding task"
    mock_task.task_dir = Path("/tasks/test-task")

    mock_paths = Mock()
    mock_paths.environment_dir = Path("/tasks/test-task/environment")
    mock_paths.test_path = Path("/tasks/test-task/tests/test.py")
    mock_paths.tests_dir = Path("/tasks/test-task/tests")
    mock_paths.solution_dir = Path("/tasks/test-task/solution")
    mock_paths.solve_path = Path("/tasks/test-task/solution/solve.py")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 2.0
    mock_env_config.memory_mb = 4096
    mock_env_config.docker_image = "python:3.11"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    mock_verifier_config = Mock()
    mock_verifier_config.timeout_sec = 300
    mock_verifier_config.env = {}
    mock_task.config.verifier = mock_verifier_config
    mock_task.config.task = None
    mock_task.config.model_dump = Mock(return_value={"test": "config"})

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_task_to_sample(mock_task)

        assert isinstance(result, Sample)
        assert result.input == "Complete this coding task"
        assert result.id == "test-task"

        assert result.metadata is not None
        assert result.metadata["task_name"] == "test-task"
        assert result.metadata["task_dir"] == str(mock_task.task_dir)
        assert result.metadata["test_path"] == str(mock_paths.test_path)
        assert result.metadata["tests_dir"] == str(mock_paths.tests_dir)
        assert result.metadata["solution_dir"] == str(mock_paths.solution_dir)
        assert result.metadata["solve_path"] == str(mock_paths.solve_path)
        assert result.metadata["verifier_timeout_sec"] == 300
        assert result.metadata["harbor_config"] == {"test": "config"}


def test_harbor_task_to_sample_sandbox_spec():
    """Test that SandboxEnvironmentSpec is correctly created with docker and compose config."""
    # Setup mock Harbor task
    mock_task = Mock()
    mock_task.name = "test-task"
    mock_task.instruction = "Test instruction"
    mock_task.task_dir = Path("/tasks/test-task")

    mock_paths = Mock()
    mock_paths.environment_dir = Path("/tasks/test-task/environment")
    mock_paths.test_path = Path("/tasks/test-task/tests/test.py")
    mock_paths.tests_dir = Path("/tasks/test-task/tests")
    mock_paths.solution_dir = Path("/tasks/test-task/solution")
    mock_paths.solve_path = Path("/tasks/test-task/solution/solve.py")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = "ubuntu:latest"
    mock_env_config.network_mode = "no-network"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    mock_verifier_config = Mock()
    mock_verifier_config.timeout_sec = 60
    mock_verifier_config.env = {}
    mock_task.config.verifier = mock_verifier_config
    mock_task.config.task = None
    mock_task.config.model_dump = Mock(return_value={})

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_task_to_sample(mock_task)

        assert isinstance(result.sandbox, SandboxEnvironmentSpec)
        assert result.sandbox.type == "docker"
        assert isinstance(result.sandbox.config, ComposeConfig)

        compose_config = result.sandbox.config
        assert compose_config.services is not None
        assert "main" in compose_config.services

        service = compose_config.services["main"]
        assert service.image == "ubuntu:latest"
        assert service.cpus == 1.0
        # 6GB minimum is applied (config has 2048m which is below minimum)
        assert service.mem_limit == "6144m"
        assert service.network_mode == "none"


def test_harbor_to_compose_config_with_gpu_settings():
    """Test GPU configuration is correctly applied to ComposeService."""
    # Setup mock Harbor task with GPU requirements
    mock_task = Mock()
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 2.0
    mock_env_config.memory_mb = 4096
    mock_env_config.docker_image = "nvidia/cuda:12.0-base"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 2
    mock_env_config.gpu_types = ["H100", "A100"]
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

        assert isinstance(result, ComposeConfig)
        assert result.services is not None
        assert "main" in result.services

        service = result.services["main"]
        assert service.deploy is not None
        assert service.deploy.resources is not None
        assert service.deploy.resources.reservations is not None
        assert service.deploy.resources.reservations.devices is not None
        assert len(service.deploy.resources.reservations.devices) == 1

        device = service.deploy.resources.reservations.devices[0]
        assert isinstance(device, ComposeDeviceReservation)
        assert device.count == 2
        assert device.capabilities == ["gpu"]
        assert device.options is not None
        assert device.options["gpu_types"] == "H100,A100"


def test_harbor_to_compose_config_without_gpus():
    """Test that no GPU deployment config is created when gpus=0."""
    # Setup mock Harbor task without GPU requirements
    mock_task = Mock()
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = "ubuntu:latest"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

        service = result.services["main"]
        # deploy should be None when gpus=0
        assert service.deploy is None


def test_harbor_to_compose_config_with_gpus_no_types():
    """Test GPU configuration without specific GPU types."""
    # Setup mock Harbor task with GPUs but no specific types
    mock_task = Mock()
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = "tensorflow/tensorflow:latest-gpu"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 1
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

        service = result.services["main"]
        assert service.deploy is not None
        assert service.deploy.resources is not None
        assert service.deploy.resources.reservations is not None
        assert service.deploy.resources.reservations.devices is not None

        device = service.deploy.resources.reservations.devices[0]
        assert device.count == 1
        assert device.capabilities == ["gpu"]
        # options should be None when no gpu_types specified
        assert device.options is None


def test_harbor_to_compose_config_with_malformed_yaml(tmp_path: Path):
    """Test harbor_to_compose_config with malformed YAML file."""
    # Create task with malformed docker-compose.yaml
    env_dir = tmp_path / "environment"
    env_dir.mkdir()

    # Create malformed YAML (unclosed quote)
    compose_yaml = env_dir / "docker-compose.yaml"
    compose_yaml.write_text(
        """
services:
  default:
    image: "test:latest
    cpus: 1
    """,
        encoding="utf-8",
    )

    mock_task = Mock()
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = env_dir
    mock_task.config = Mock()
    mock_task.config.environment = Mock()
    mock_task.config.environment.cpus = 1.0
    mock_task.config.environment.memory_mb = 2048
    mock_task.config.environment.gpus = 0
    mock_task.config.environment.gpu_types = None
    mock_task.config.environment.healthcheck = None
    mock_task.config.environment.docker_image = None
    mock_task.config.environment.env = {}

    with pytest.raises(yaml.YAMLError):
        harbor_to_compose_config(mock_task)


def test_harbor_task_to_sample_with_verifier_env():
    """Test that verifier_env is properly extracted and added to sample metadata."""
    # Setup mock Harbor task
    mock_task = Mock()
    mock_task.name = "test-task"
    mock_task.instruction = "Complete this task"
    mock_task.task_dir = Path("/tasks/test-task")

    mock_paths = Mock()
    mock_paths.environment_dir = Path("/tasks/test-task/environment")
    mock_paths.test_path = Path("/tasks/test-task/tests/test.sh")
    mock_paths.tests_dir = Path("/tasks/test-task/tests")
    mock_paths.solution_dir = Path("/tasks/test-task/solution")
    mock_paths.solve_path = Path("/tasks/test-task/solution/solve.sh")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = "python:3.11"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    # Mock verifier config with env vars
    mock_verifier_config = Mock()
    mock_verifier_config.timeout_sec = 600
    mock_verifier_config.env = {
        "OPENAI_API_KEY": "${OPENAI_API_KEY}",
        "MODEL_NAME": "gpt-4o",
    }
    mock_task.config.verifier = mock_verifier_config
    mock_task.config.task = None
    mock_task.config.model_dump = Mock(return_value={"test": "config"})

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_task_to_sample(
            mock_task, host_env_allow=frozenset({"OPENAI_API_KEY"})
        )

        assert isinstance(result, Sample)
        assert result.metadata is not None
        assert "verifier_env" in result.metadata
        assert result.metadata["verifier_env"] == {
            "OPENAI_API_KEY": "${OPENAI_API_KEY}",
            "MODEL_NAME": "gpt-4o",
        }


def test_harbor_task_to_sample_without_verifier_env():
    """Test that verifier_env defaults to empty dict when not specified."""
    # Setup mock Harbor task
    mock_task = Mock()
    mock_task.name = "test-task"
    mock_task.instruction = "Complete this task"
    mock_task.task_dir = Path("/tasks/test-task")

    mock_paths = Mock()
    mock_paths.environment_dir = Path("/tasks/test-task/environment")
    mock_paths.test_path = Path("/tasks/test-task/tests/test.sh")
    mock_paths.tests_dir = Path("/tasks/test-task/tests")
    mock_paths.solution_dir = Path("/tasks/test-task/solution")
    mock_paths.solve_path = Path("/tasks/test-task/solution/solve.sh")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1.0
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = "python:3.11"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    # Mock verifier config without env vars (Harbor's default empty-dict).
    mock_verifier_config = Mock()
    mock_verifier_config.timeout_sec = 600
    mock_verifier_config.env = {}
    mock_task.config.verifier = mock_verifier_config
    mock_task.config.task = None
    mock_task.config.model_dump = Mock(return_value={"test": "config"})

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_task_to_sample(mock_task)

        assert isinstance(result, Sample)
        assert result.metadata is not None
        assert "verifier_env" in result.metadata
        assert result.metadata["verifier_env"] == {}


def test_harbor_task_to_sample_with_package_info():
    """When ``[task]`` is present in task.toml, surface package metadata."""
    mock_task = Mock()
    mock_task.name = "harbor/hello-world"
    mock_task.instruction = "Say hello."
    mock_task.task_dir = Path("/tasks/harbor-hello-world")

    mock_paths = Mock()
    mock_paths.environment_dir = Path("/tasks/harbor-hello-world/environment")
    mock_paths.test_path = Path("/tasks/harbor-hello-world/tests/test.sh")
    mock_paths.tests_dir = Path("/tasks/harbor-hello-world/tests")
    mock_paths.solution_dir = Path("/tasks/harbor-hello-world/solution")
    mock_paths.solve_path = Path("/tasks/harbor-hello-world/solution/solve.sh")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = "python:3.11"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    mock_task.config.verifier = Mock(timeout_sec=60, env={}, user=None)
    mock_task.config.agent = Mock(user=None)
    mock_task.config.solution = Mock(env={})
    mock_task.config.model_dump = Mock(return_value={})

    # Realistic PackageInfo payload — note ``authors`` is a list of pydantic
    # models in production; we mock model_dump() to return its dict form.
    package = Mock()
    package.name = "harbor/hello-world"
    package.description = "A friendly greeting"
    package.keywords = ["hello", "world"]
    author = Mock()
    author.model_dump = Mock(
        return_value={"name": "Alice", "email": "alice@example.com"}
    )
    package.authors = [author]
    mock_task.config.task = package

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_task_to_sample(mock_task)

    assert result.metadata is not None
    assert result.metadata["package_name"] == "harbor/hello-world"
    assert result.metadata["package_description"] == "A friendly greeting"
    assert result.metadata["package_keywords"] == ["hello", "world"]
    assert result.metadata["package_authors"] == [
        {"name": "Alice", "email": "alice@example.com"}
    ]


@pytest.mark.parametrize(
    "verifier_config,agent_config,expected_verifier,expected_agent",
    [
        pytest.param(
            Mock(timeout_sec=60, env={}, user=None),
            Mock(user=None),
            None,
            None,
            id="both-none",
        ),
        pytest.param(
            Mock(timeout_sec=60, env={}, user="agent"),
            Mock(user="root"),
            "agent",
            "root",
            id="both-strings",
        ),
        pytest.param(
            Mock(timeout_sec=60, env={}, user=1000),
            Mock(user="agent"),
            "1000",
            "agent",
            id="int-uid-coerced-mock",
        ),
        pytest.param(
            VerifierConfig(timeout_sec=60, user=1000),
            AgentConfig(user="agent"),
            "1000",
            "agent",
            id="int-uid-coerced-real-pydantic",
        ),
    ],
)
def test_harbor_task_to_sample_user_fields(
    verifier_config: Any,
    agent_config: Any,
    expected_verifier: str | None,
    expected_agent: str | None,
) -> None:
    """User fields from ``[verifier]`` / ``[agent]`` flow into ``Sample.metadata``."""
    mock_task = Mock()
    mock_task.name = "test-task"
    mock_task.instruction = "x"
    mock_task.task_dir = Path("/t")
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/t/env")
    mock_task.paths.test_path = Path("/t/tests/test.sh")
    mock_task.paths.tests_dir = Path("/t/tests")
    mock_task.paths.solution_dir = Path("/t/solution")
    mock_task.paths.solve_path = Path("/t/solution/solve.sh")

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 1
    mock_env_config.memory_mb = 2048
    mock_env_config.docker_image = "python:3.11"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    mock_task.config.verifier = verifier_config
    mock_task.config.agent = agent_config
    mock_task.config.solution = Mock(env={})
    mock_task.config.task = None
    mock_task.config.model_dump = Mock(return_value={})

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_task_to_sample(mock_task)

    assert result.metadata is not None
    assert result.metadata["verifier_user"] == expected_verifier
    assert result.metadata["agent_user"] == expected_agent


@pytest.fixture
def mock_harbor_task():
    """Create a mock Harbor task with standard test configuration."""
    mock_task = Mock()
    mock_task.name = "test-task"
    mock_task.instruction = "Test instruction"
    mock_task.task_dir = Path("/tasks/test-task")

    mock_paths = Mock()
    mock_paths.environment_dir = Path("/tasks/test-task/environment")
    mock_paths.test_path = Path("/tasks/test-task/tests/test.py")
    mock_paths.tests_dir = Path("/tasks/test-task/tests")
    mock_paths.solution_dir = Path("/tasks/test-task/solution")
    mock_paths.solve_path = Path("/tasks/test-task/solution/solve.py")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 2
    mock_env_config.memory_mb = 4096
    mock_env_config.docker_image = "ubuntu:latest"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 1
    mock_env_config.gpu_types = ["H100"]
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    mock_verifier_config = Mock()
    mock_verifier_config.timeout_sec = 300
    mock_verifier_config.env = {}
    mock_verifier_config.user = None
    mock_task.config.verifier = mock_verifier_config

    mock_agent_config = Mock()
    mock_agent_config.user = None
    mock_task.config.agent = mock_agent_config

    mock_solution_config = Mock()
    mock_solution_config.env = {}
    mock_task.config.solution = mock_solution_config

    mock_task.config.task = None
    mock_task.config.model_dump = Mock(return_value={})

    return mock_task


@pytest.mark.parametrize(
    "override_cpus,override_memory_mb,override_gpus,expected_cpus,expected_memory,expected_gpus",
    [
        # Override all parameters
        (8, 16384, 4, 8, "16384m", 4),
        # Override only cpus (memory uses 6GB minimum since config has 4GB)
        (16, None, None, 16, "6144m", 1),
        # Override only memory
        (None, 8192, None, 2, "8192m", 1),
        # Override only gpus (memory uses 6GB minimum since config has 4GB)
        (None, None, 2, 2, "6144m", 2),
        # Override to zero gpus (memory uses 6GB minimum since config has 4GB)
        (None, None, 0, 2, "6144m", None),
        # No overrides (memory uses 6GB minimum since config has 4GB)
        (None, None, None, 2, "6144m", 1),
    ],
)
def test_harbor_to_compose_config_overrides(
    mock_harbor_task: Any,
    override_cpus: int | None,
    override_memory_mb: int | None,
    override_gpus: int | None,
    expected_cpus: int,
    expected_memory: str,
    expected_gpus: int | None,
):
    """Test that override parameters correctly override task config values."""
    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(
            mock_harbor_task,
            override_cpus=override_cpus,
            override_memory_mb=override_memory_mb,
            override_gpus=override_gpus,
        )

        service = result.services["main"]
        assert service.cpus == expected_cpus
        assert service.mem_limit == expected_memory

        if expected_gpus is None:
            assert service.deploy is None
        else:
            assert service.deploy is not None
            assert service.deploy.resources is not None
            assert service.deploy.resources.reservations is not None
            assert service.deploy.resources.reservations.devices is not None
            device = service.deploy.resources.reservations.devices[0]
            assert device.count == expected_gpus


def test_harbor_task_to_sample_passes_overrides(mock_harbor_task: Any):
    """Test that harbor_task_to_sample correctly passes overrides through."""
    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_task_to_sample(
            mock_harbor_task,
            override_cpus=8,
            override_memory_mb=16384,
            override_gpus=4,
        )

        assert result.sandbox is not None
        compose_config = result.sandbox.config
        service = compose_config.services["main"]

        assert service.cpus == 8
        assert service.mem_limit == "16384m"
        assert service.deploy is not None
        assert service.deploy.resources is not None
        assert service.deploy.resources.reservations is not None
        assert service.deploy.resources.reservations.devices is not None
        device = service.deploy.resources.reservations.devices[0]
        assert device.count == 4


MULTI_SERVICE_YAML = """\
services:
  main:
    image: ${MAIN_IMAGE_NAME}
    command: tail -f /dev/null
  helper:
    image: redis:7
"""


def _make_multi_service_task(
    cpus: float = 4,
    memory_mb: int = 8192,
    gpus: int = 0,
    gpu_types: list[str] | None = None,
    network_mode: str = "public",
) -> Mock:
    mock_task = Mock()
    mock_task.name = "multi-svc-task"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/task/environment")
    mock_task.config.environment = Mock()
    mock_task.config.environment.cpus = cpus
    mock_task.config.environment.memory_mb = memory_mb
    mock_task.config.environment.gpus = gpus
    mock_task.config.environment.gpu_types = gpu_types
    mock_task.config.environment.healthcheck = None
    mock_task.config.environment.network_mode = network_mode
    mock_task.config.verifier.env = {}
    mock_task.config.environment.env = {}
    mock_task.config.environment.docker_image = None
    return mock_task


def test_multi_service_resources_only_on_default_service():
    """Only the default ('main') service gets resource limits."""
    mock_task = _make_multi_service_task(cpus=4, memory_mb=8192)

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=MULTI_SERVICE_YAML)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(mock_task)

    # Default service ("main") gets resources
    assert result.services["main"].cpus == 4
    assert result.services["main"].mem_limit == "8192m"

    # Sidecar ("helper") is untouched
    assert result.services["helper"].cpus is None
    assert result.services["helper"].mem_limit is None


def test_multi_service_overrides_only_on_default_service():
    """Overrides are applied only to the default service."""
    mock_task = _make_multi_service_task()

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=MULTI_SERVICE_YAML)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(
            mock_task, override_cpus=2, override_memory_mb=4096
        )

    assert result.services["main"].cpus == 2
    assert result.services["main"].mem_limit == "4096m"
    assert result.services["helper"].cpus is None
    assert result.services["helper"].mem_limit is None


def test_multi_service_gpu_only_on_default_service():
    """GPU deploy config is applied only to the default service."""
    mock_task = _make_multi_service_task(gpus=1, gpu_types=["H100"])

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=MULTI_SERVICE_YAML)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(mock_task)

    assert result.services["main"].deploy is not None
    assert result.services["helper"].deploy is None


def test_multi_service_network_isolation_all_services():
    """Network isolation applies to all services, not just default."""
    mock_task = _make_multi_service_task(network_mode="no-network")

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=MULTI_SERVICE_YAML)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(mock_task)

    assert result.services["main"].network_mode == "none"
    assert result.services["helper"].network_mode == "none"


def test_multi_service_x_default_takes_priority():
    """A service with x-default: true is chosen over name-based matching."""
    yaml_with_x_default = """\
services:
  main:
    image: python:3.11
  sidecar:
    image: redis:7
    x-default: true
"""
    mock_task = _make_multi_service_task(cpus=8, memory_mb=16384)

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=yaml_with_x_default)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(mock_task)

    # x-default service gets resources, not "main"
    assert result.services["sidecar"].cpus == 8
    assert result.services["sidecar"].mem_limit == "16384m"
    assert result.services["main"].cpus is None
    assert result.services["main"].mem_limit is None


def test_multi_service_resources_on_added_main():
    """With no 'default', 'main' or x-default service, ``main`` is added and gets them."""
    yaml_no_default = """\
services:
  app:
    image: python:3.11
  db:
    image: postgres:16
"""
    mock_task = _make_multi_service_task(cpus=2, memory_mb=8192)

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=yaml_no_default)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(mock_task)

    assert result.services["main"].cpus == 2
    assert result.services["main"].mem_limit == "8192m"
    assert result.services["app"].cpus is None
    assert result.services["db"].cpus is None
    assert result.services["db"].mem_limit is None


def test_expand_compose_vars_basic():
    """Test that ${VAR} references are expanded in compose YAML."""
    mock_task = Mock()
    mock_task.config.environment.docker_image = None
    mock_task.name = "my-task"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/cache/tasks/abc/my-task/environment")
    mock_task.config.verifier.env = {}
    mock_task.config.environment.env = {}

    raw = """\
services:
  main:
    build:
      context: ${CONTEXT_DIR}
      dockerfile: Dockerfile
    image: ${MAIN_IMAGE_NAME}
    deploy:
      resources:
        limits:
          cpus: ${CPUS}
          memory: ${MEMORY}
"""
    result = _expand_compose_vars(raw, mock_task, cpus=4.0, memory_mb=8192)

    assert "${" not in result
    assert str(mock_task.paths.environment_dir) in result
    assert _hb(mock_task) in result
    assert "cpus: 4" in result
    assert "memory: 8192M" in result


def test_expand_compose_vars_no_vars():
    """Test that YAML without variables is returned unchanged."""
    mock_task = Mock()
    mock_task.name = "t"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/env")
    mock_task.config.verifier.env = {}
    mock_task.config.environment.env = {}

    raw = "services:\n  default:\n    image: python:3.12\n"
    assert _expand_compose_vars(raw, mock_task, 1.0, 2048) == raw


def test_expand_compose_vars_unknown_left_as_is():
    """Test that unknown variables are left as literal strings."""
    mock_task = Mock()
    mock_task.config.environment.docker_image = None
    mock_task.name = "t"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/env")
    mock_task.config.verifier.env = {}
    mock_task.config.environment.env = {}

    raw = "image: ${UNKNOWN_VAR}"
    result = _expand_compose_vars(raw, mock_task, 1.0, 2048)
    assert result == "image: ${UNKNOWN_VAR}"


@pytest.mark.parametrize(
    "raw,cpus,expected",
    [
        # Unknown var falls back to the default.
        ("image: ${UNKNOWN:-fallback-image}", 1.0, "image: fallback-image"),
        # Known var wins over the default.
        ("cpus: ${CPUS:-99}", 4.0, "cpus: 4"),
    ],
)
def test_expand_compose_vars_default_syntax(
    raw: str, cpus: float, expected: str
) -> None:
    """``${VAR:-default}`` is resolved per Harbor 0.6.3+ template syntax."""
    mock_task = Mock()
    mock_task.config.environment.docker_image = None
    mock_task.name = "t"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/env")
    mock_task.config.verifier.env = {}
    mock_task.config.environment.env = {}

    assert _expand_compose_vars(raw, mock_task, cpus, memory_mb=2048) == expected


def test_expand_compose_vars_image_name_sanitized_for_package_task():
    """Sanitize ``MAIN_IMAGE_NAME`` for package-style task names."""
    mock_task = Mock()
    mock_task.config.environment.docker_image = None
    mock_task.name = "harbor/Hello.World"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/env")
    mock_task.config.verifier.env = {}
    mock_task.config.environment.env = {}

    result = _expand_compose_vars("image: ${MAIN_IMAGE_NAME}", mock_task, 1.0, 2048)
    assert result == f"image: {_hb(mock_task)}"


def test_expand_compose_vars_test_dir_from_verifier_env():
    """Test that TEST_DIR is pulled from verifier env if set."""
    mock_task = Mock()
    mock_task.config.environment.docker_image = None
    mock_task.name = "t"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/env")
    mock_task.config.verifier.env = {"TEST_DIR": "/custom/tests"}
    mock_task.config.environment.env = {}

    raw = "TEST_DIR=${TEST_DIR}"
    result = _expand_compose_vars(raw, mock_task, 1.0, 2048)
    assert result == "TEST_DIR=/custom/tests"


@pytest.mark.parametrize(
    "task_env,raw,cpus,expected_substring,reason",
    [
        # Plain literal values from task.toml become substitutable in compose.
        (
            {"LOG_LEVEL": "DEBUG"},
            "env: ${LOG_LEVEL}",
            1.0,
            "env: DEBUG",
            "task-env literal value substitutes",
        ),
        # Built-in keys (CPUS, MEMORY, …) win on collision via setdefault.
        (
            {"CPUS": "999"},
            "cpus: ${CPUS}",
            4.0,
            "cpus: 4",
            "built-in CPUS wins over task-env shadow",
        ),
    ],
)
def test_expand_compose_vars_task_env(
    task_env: dict[str, str],
    raw: str,
    cpus: float,
    expected_substring: str,
    reason: str,
) -> None:
    """``[environment].env`` entries flow into the substitution map."""
    mock_task = Mock()
    mock_task.config.environment.docker_image = None
    mock_task.name = "t"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/env")
    mock_task.config.verifier.env = {}
    mock_task.config.environment.env = task_env
    mock_task.config.environment.docker_image = None

    result = _expand_compose_vars(raw, mock_task, cpus, 2048)
    assert expected_substring in result, reason


def _make_expand_task(task_env: dict[str, str]) -> Mock:
    mock_task = Mock()
    mock_task.name = "t"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/env")
    mock_task.config.verifier.env = {}
    mock_task.config.environment.env = task_env
    mock_task.config.environment.docker_image = None
    return mock_task


def test_expand_compose_vars_resolves_host_ref_in_yaml(
    monkeypatch: pytest.MonkeyPatch,
):
    """An allowed ``${HOST_VAR}`` in the compose text is baked in from ``os.environ``.

    Resolving orchestrator-side is what lets the secret reach a remote DinD
    provider whose ``docker compose`` can't see the host environment.
    """
    monkeypatch.setenv("MY_SECRET", "sk-resolved")
    mock_task = _make_expand_task({})

    result = _expand_compose_vars(
        "env: ${MY_SECRET}", mock_task, 1.0, 2048, allow=frozenset({"MY_SECRET"})
    )
    assert result == "env: sk-resolved"


def test_expand_compose_vars_resolves_host_ref_via_task_env(
    monkeypatch: pytest.MonkeyPatch,
):
    """A task-env value referencing an allowed host var resolves to the host value."""
    monkeypatch.setenv("MY_SECRET", "sk-resolved")
    mock_task = _make_expand_task({"API_KEY": "${MY_SECRET}"})

    result = _expand_compose_vars(
        "env: ${API_KEY}", mock_task, 1.0, 2048, allow=frozenset({"MY_SECRET"})
    )
    assert result == "env: sk-resolved"


def test_expand_compose_vars_unknown_host_ref_left_literal(
    monkeypatch: pytest.MonkeyPatch,
):
    """An unknown ref with no default is left literal (compose YAML is lenient).

    Harbor lets ``docker compose`` resolve these at run-time, so we don't raise
    on bare compose-text references the orchestrator can't satisfy.
    """
    monkeypatch.delenv("TOTALLY_UNKNOWN_VAR", raising=False)
    mock_task = _make_expand_task({})

    result = _expand_compose_vars("env: ${TOTALLY_UNKNOWN_VAR}", mock_task, 1.0, 2048)
    assert result == "env: ${TOTALLY_UNKNOWN_VAR}"


def test_expand_compose_vars_missing_host_ref_in_task_env_raises(
    monkeypatch: pytest.MonkeyPatch,
):
    """A task-env value with an unset, allowed host var (no default) fails fast.

    Mirrors harbor's ``resolve_env_vars`` building ``_compose_task_env``.
    """
    monkeypatch.delenv("MISSING_VAR", raising=False)
    mock_task = _make_expand_task({"API_KEY": "${MISSING_VAR}"})

    with pytest.raises(ValueError, match="MISSING_VAR"):
        _expand_compose_vars(
            "env: ${API_KEY}", mock_task, 1.0, 2048, allow=frozenset({"MISSING_VAR"})
        )


def test_expand_compose_vars_in_harbor_to_compose_config(tmp_path: Path):
    """Test end-to-end: variables in compose YAML values are expanded."""
    env_dir = tmp_path / "environment"
    env_dir.mkdir()

    compose_yaml = env_dir / "docker-compose.yaml"
    compose_yaml.write_text(
        """\
services:
  default:
    build:
      context: ${CONTEXT_DIR}
      dockerfile: Dockerfile
    image: ${MAIN_IMAGE_NAME}
""",
        encoding="utf-8",
    )

    # Create a Dockerfile so the build context is valid
    (env_dir / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")

    mock_task = Mock()
    mock_task.name = "test-task"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = env_dir
    mock_task.config.environment = Mock()
    mock_task.config.environment.cpus = 2
    mock_task.config.environment.memory_mb = 8192
    mock_task.config.environment.gpus = 0
    mock_task.config.environment.gpu_types = None
    mock_task.config.environment.healthcheck = None
    mock_task.config.environment.network_mode = "public"
    mock_task.config.environment.env = {}
    mock_task.config.verifier.env = {}

    result = harbor_to_compose_config(mock_task)

    service = result.services["default"]
    assert service.image == _hb(mock_task)
    assert isinstance(service.build, ComposeBuild)
    assert service.build.context == str(env_dir)


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("3", "3"),
        ("-5", "-5"),
        ("0022", "18"),
        ("0x1A", "26"),
        ("18446744073709551615", "18446744073709551615"),
        ("0xFFFFFFFFFFFFFFFF", "18446744073709551615"),
        ("-9223372036854775808", "-9223372036854775808"),
        ("1.0", "1"),
        ("1.50", "1.5"),
        ("-0.0", "-0"),
        ("999999.0", "999999"),
        ("1000000.0", "1e+06"),
        ("1234567.5", "1.2345675e+06"),
        ("0.0001", "0.0001"),
        ("0.00001", "1e-05"),
        (".inf", "+Inf"),
        (".nan", "NaN"),
        ("true", "true"),
        ("False", "false"),
        ("three", "three"),
    ],
)
def test_compose_literal_environment_value_becomes_compose_string(
    tmp_path: Path, literal: str, expected: str
):
    """A number or boolean written in ``environment`` loads as Compose's string.

    Each expected string is what ``docker compose config`` gives for the
    literal. Pairs either side of a threshold (``999999.0``/``1000000.0``,
    ``0.0001``/``0.00001``) check where the spelling switches.
    """
    mock_task = _write_compose_task(
        tmp_path,
        f"""\
services:
  main:
    image: ${{MAIN_IMAGE_NAME}}
  sim:
    image: python:3.12
    environment:
      VALUE: {literal}
      UNSET:
  listed:
    image: python:3.12
    environment:
      - LISTED=3
      - PASSED_THROUGH
""",
    )

    result = harbor_to_compose_config(
        mock_task, host_env_allow=frozenset({"UNSET", "PASSED_THROUGH"})
    )

    assert result.services["sim"].environment == {"VALUE": expected, "UNSET": None}
    assert result.services["listed"].environment == ["LISTED=3", "PASSED_THROUGH"]


@pytest.mark.parametrize(
    "literal",
    [
        "18446744073709551616",
        "-9223372036854775809",
        "0x52908400098527886E0F7030069857D2E4169EE7",
    ],
)
def test_compose_literal_environment_integer_outside_64_bits_raises(
    tmp_path: Path, literal: str
):
    """An integer outside the 64-bit range fails rather than change its text.

    Compose keeps the hex value as written and turns the decimal ones into
    floats, and the spelling is gone once parsed, so neither can be matched.
    """
    mock_task = _write_compose_task(
        tmp_path,
        f"""\
services:
  main:
    image: ${{MAIN_IMAGE_NAME}}
    environment:
      ADDR: {literal}
""",
    )

    with pytest.raises(ValueError, match="ADDR in service 'main'.*Quote the value"):
        harbor_to_compose_config(mock_task)


@pytest.mark.parametrize(
    ("reference", "host_value", "expected"),
    [
        ("${SUBST_VALUE:-3.10}", None, "3.10"),
        ("${SUBST_VALUE:-0022}", None, "0022"),
        ("${SUBST_VALUE:-False}", None, "False"),
        ("${SUBST_VALUE:-}", None, ""),
        ("${SUBST_VALUE}", "3.10", "3.10"),
        ("${SUBST_VALUE}", "a: b", "a: b"),
        ("${SUBST_VALUE}", "abc #def", "abc #def"),
        ("${SUBST_VALUE}", 'say "hi"', 'say "hi"'),
        ("${SUBST_VALUE}", "one\nTWO: 2", "one\nTWO: 2"),
    ],
)
def test_compose_substituted_value_keeps_its_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reference: str,
    host_value: str | None,
    expected: str,
):
    """A substituted value is the exact text, written plain, quoted or in a list.

    It is never read as YAML: as in Compose, ``3.10`` is not the number 3.1,
    an empty default is an empty string, and ``: `` or `` #`` in a host
    value does not change the file.
    """
    if host_value is None:
        monkeypatch.delenv("SUBST_VALUE", raising=False)
    else:
        monkeypatch.setenv("SUBST_VALUE", host_value)
    mock_task = _write_compose_task(
        tmp_path,
        f"""\
services:
  main:
    image: ${{MAIN_IMAGE_NAME}}
  plain:
    image: python:3.12
    environment:
      VALUE: {reference}
      AFTER: kept
  quoted:
    image: python:3.12
    environment:
      VALUE: "{reference}"
  listed:
    image: python:3.12
    environment:
      - VALUE={reference}
""",
    )

    result = harbor_to_compose_config(
        mock_task, host_env_allow=frozenset({"SUBST_VALUE"})
    )

    assert result.services["plain"].environment == {"VALUE": expected, "AFTER": "kept"}
    assert result.services["quoted"].environment == {"VALUE": expected}
    assert result.services["listed"].environment == [f"VALUE={expected}"]


def test_compose_reference_in_typed_field_converts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A reference substituted into a typed field arrives as text.

    Fields typed int, bool or float read the text as that type. Fields that
    take a string or a number keep the text, which Compose reads the same
    way as the number when it runs the converted file. ``${CPUS}`` and
    ``${MEMORY}`` are filled from the task's limits.
    """
    for name in ("INIT", "RETRIES", "NOFILE", "PIDS", "SHM", "PORT", "EXPOSE"):
        monkeypatch.delenv(name, raising=False)
    mock_task = _write_compose_task(
        tmp_path,
        """\
services:
  main:
    image: ${MAIN_IMAGE_NAME}
    cpus: ${CPUS}
    mem_limit: ${MEMORY}
    init: ${INIT:-true}
    healthcheck:
      test: [CMD, "true"]
      retries: ${RETRIES:-3}
    ulimits:
      nofile: ${NOFILE:-65535}
    pids_limit: ${PIDS:-100}
    shm_size: ${SHM:-1024}
    ports: ["${PORT:-8080}"]
    expose: ["${EXPOSE:-9000}"]
""",
    )
    mock_task.config.environment.cpus = 2
    mock_task.config.environment.memory_mb = 8192

    service = harbor_to_compose_config(
        mock_task, compose_allow=frozenset({"external-resources"})
    ).services["main"]

    assert service.cpus == 2.0
    assert service.mem_limit == "8192m"
    assert service.init is True
    assert service.healthcheck is not None
    assert service.healthcheck.retries == 3
    assert service.ulimits == {"nofile": 65535}
    assert service.pids_limit == "100"
    assert service.shm_size == "1024"
    assert service.ports == ["8080"]
    assert service.expose == ["9000"]


@pytest.mark.parametrize(
    ("written", "expected"),
    [
        ("http://$${ESCAPED:-172.30.0.2}:5000", "http://$${ESCAPED:-172.30.0.2}:5000"),
        ("http://${ESCAPED:-172.30.0.2}:5000", "http://172.30.0.2:5000"),
        ("$$${ESCAPED:-d}", "$$d"),
        ("echo $$HOME", "echo $$HOME"),
    ],
)
def test_compose_dollar_escape_is_left_for_compose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, written: str, expected: str
):
    """``$$`` is Compose's escape for ``$``; it is kept, not substituted into."""
    monkeypatch.delenv("ESCAPED", raising=False)
    mock_task = _write_compose_task(
        tmp_path,
        f"""\
services:
  main:
    image: ${{MAIN_IMAGE_NAME}}
    command: ["sh", "-c", "{written}"]
""",
    )

    result = harbor_to_compose_config(mock_task)

    assert result.services["main"].command == ["sh", "-c", expected]


def test_compose_reference_in_key_is_not_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """As in Compose, only values are substituted; a key stays as written."""
    monkeypatch.setenv("KEY_NAME", "RENAMED")
    mock_task = _write_compose_task(
        tmp_path,
        """\
services:
  main:
    image: ${MAIN_IMAGE_NAME}
    environment:
      ${KEY_NAME}: ${KEY_NAME}
""",
    )

    result = harbor_to_compose_config(mock_task, host_env_allow=frozenset({"KEY_NAME"}))

    assert result.services["main"].environment == {"${KEY_NAME}": "RENAMED"}


@pytest.mark.parametrize(
    "service_yaml",
    ["    command: [echo, ${MSG:-hi}]\n", "    environment: {A: ${MSG:-hi}}\n"],
)
def test_compose_unquoted_reference_in_flow_collection_fails_to_parse(
    tmp_path: Path, service_yaml: str
):
    """An unquoted ``${...}`` inside ``[...]`` or ``{...}`` is not valid YAML.

    The file is parsed before substitution, as in Compose, which rejects it
    too. Quoting the reference fixes both.
    """
    mock_task = _write_compose_task(
        tmp_path, "services:\n  main:\n    image: ${MAIN_IMAGE_NAME}\n" + service_yaml
    )

    with pytest.raises(yaml.YAMLError):
        harbor_to_compose_config(mock_task)


def test_compose_values_reached_through_an_alias_are_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Values reached through a YAML alias are expanded at every use."""
    monkeypatch.delenv("SHARED_VALUE", raising=False)
    mock_task = _write_compose_task(
        tmp_path,
        """\
x-env: &env
  SHARED: ${SHARED_VALUE:-3.10}
services:
  main:
    image: ${MAIN_IMAGE_NAME}
    environment: *env
  sidecar:
    image: python:3.12
    environment: *env
""",
    )

    result = harbor_to_compose_config(mock_task)

    assert result.services["main"].environment == {"SHARED": "3.10"}
    assert result.services["sidecar"].environment == {"SHARED": "3.10"}


def test_harbor_to_compose_config_compose_yaml_build_without_image_gets_stable_tag(
    tmp_path: Path,
):
    """Compose YAML services with ``build:`` but no ``image:`` get a deterministic tag.

    Without this, Compose auto-names the build as ``<project>-<service>`` —
    and the project name carries a random suffix that ``compose_cleanup_images``
    deletes on shutdown. The injected tag tracks the task name plus the
    service name so multi-service compose files don't collide on a single
    image.
    """
    env_dir = tmp_path / "environment"
    env_dir.mkdir()

    # Two services that both build, neither sets image: — the case that
    # vanilla docker-compose tutorials produce.
    compose_yaml = env_dir / "docker-compose.yaml"
    compose_yaml.write_text(
        """\
services:
  default:
    build:
      context: ${CONTEXT_DIR}
      dockerfile: Dockerfile
  worker:
    build:
      context: ${CONTEXT_DIR}
""",
        encoding="utf-8",
    )
    (env_dir / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")

    mock_task = Mock()
    mock_task.name = "Compose/Multi-Service"  # exercise sanitization too
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = env_dir
    mock_task.config.environment = Mock()
    mock_task.config.environment.cpus = 1
    mock_task.config.environment.memory_mb = 6144
    mock_task.config.environment.gpus = 0
    mock_task.config.environment.gpu_types = None
    mock_task.config.environment.healthcheck = None
    mock_task.config.environment.network_mode = "public"
    mock_task.config.environment.env = {}
    mock_task.config.verifier.env = {}

    result = harbor_to_compose_config(mock_task)

    # Each service gets its own stable tag derived from task + service.
    assert result.services["default"].image == _hb(mock_task, "default")
    assert result.services["worker"].image == _hb(mock_task, "worker")
    # And neither tag starts with inspect_ai's random ``inspect-…`` project
    # prefix, so compose_cleanup_images won't delete them.
    for svc in ("default", "worker"):
        image = result.services[svc].image
        assert image is not None and not image.startswith("inspect-")


def test_harbor_to_compose_config_compose_yaml_preserves_explicit_image(
    tmp_path: Path,
):
    """We never overwrite an image: that the task author already set.

    Catches a regression where the new tag-injection loop would clobber
    literal images, ``${MAIN_IMAGE_NAME}`` references, or any other
    explicit tag the task ships with.
    """
    env_dir = tmp_path / "environment"
    env_dir.mkdir()

    compose_yaml = env_dir / "docker-compose.yaml"
    compose_yaml.write_text(
        """\
services:
  default:
    build:
      context: ${CONTEXT_DIR}
    image: my-registry/my-image:v1.2.3
  helper:
    image: redis:7
""",
        encoding="utf-8",
    )
    (env_dir / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")

    mock_task = Mock()
    mock_task.name = "explicit-image-task"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = env_dir
    mock_task.config.environment = Mock()
    mock_task.config.environment.cpus = 1
    mock_task.config.environment.memory_mb = 6144
    mock_task.config.environment.gpus = 0
    mock_task.config.environment.gpu_types = None
    mock_task.config.environment.healthcheck = None
    mock_task.config.environment.network_mode = "public"
    mock_task.config.environment.env = {}
    mock_task.config.verifier.env = {}

    result = harbor_to_compose_config(
        mock_task, compose_allow=frozenset({"image-tags"})
    )

    assert result.services["default"].image == "my-registry/my-image:v1.2.3"
    # Pure pull-only service (no build:) is also left alone.
    assert result.services["helper"].image == "redis:7"


@pytest.mark.parametrize(
    "config_memory_mb,expected_memory",
    [
        (2048, "6144m"),  # 2GB (Harbor default) -> 6GB minimum
        (4096, "6144m"),  # 4GB -> 6GB minimum
        (6144, "6144m"),  # Exactly 6GB -> 6GB
        (8192, "8192m"),  # 8GB -> respected (above minimum)
        (16384, "16384m"),  # 16GB -> respected (above minimum)
    ],
)
def test_harbor_to_compose_config_memory_minimum(
    config_memory_mb: int, expected_memory: str
):
    """Test that 6GB minimum is enforced for low/unset values, but higher values are respected."""
    mock_task = Mock()
    mock_paths = Mock()
    mock_paths.environment_dir = Path("/task/environment")
    mock_task.paths = mock_paths

    mock_env_config = Mock()
    mock_env_config.env = {}
    mock_env_config.cpus = 2
    mock_env_config.memory_mb = config_memory_mb
    mock_env_config.docker_image = "ubuntu:latest"
    mock_env_config.network_mode = "public"
    mock_env_config.gpus = 0
    mock_env_config.gpu_types = None
    mock_env_config.healthcheck = None
    mock_task.config.environment = mock_env_config

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

        service = result.services["main"]
        assert service.mem_limit == expected_memory


def _make_healthcheck_task(
    healthcheck: HealthcheckConfig | None,
    name: str = "healthcheck-task",
) -> Mock:
    """A task mock whose ``[environment]`` carries only a healthcheck."""
    mock_task = Mock()
    mock_task.name = name
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = Path("/task/environment")
    mock_task.config.environment = Mock()
    mock_task.config.environment.env = {}
    mock_task.config.environment.cpus = None
    mock_task.config.environment.memory_mb = None
    mock_task.config.environment.docker_image = "ubuntu:latest"
    mock_task.config.environment.gpus = 0
    mock_task.config.environment.gpu_types = None
    mock_task.config.environment.network_mode = "public"
    mock_task.config.environment.healthcheck = healthcheck
    mock_task.config.verifier.env = {}
    return mock_task


def test_healthcheck_mapped_on_programmatic_service():
    """A task.toml healthcheck lands on the generated default service."""
    mock_task = _make_healthcheck_task(
        HealthcheckConfig(
            command="curl -f http://localhost:8080/health",
            interval_sec=2.0,
            timeout_sec=10.0,
            start_period_sec=30.0,
            start_interval_sec=1.0,
            retries=5,
        )
    )

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

    healthcheck = result.services["main"].healthcheck
    assert healthcheck is not None
    assert healthcheck.test == ["CMD-SHELL", "curl -f http://localhost:8080/health"]
    assert healthcheck.interval == "2s"
    assert healthcheck.timeout == "10s"
    assert healthcheck.start_period == "30s"
    assert healthcheck.start_interval == "1s"
    assert healthcheck.retries == 5


def test_healthcheck_absent_leaves_service_without_one():
    """No task.toml healthcheck means no compose healthcheck."""
    mock_task = _make_healthcheck_task(None)

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

    assert result.services["main"].healthcheck is None


def test_healthcheck_defaults_omit_inert_start_interval():
    """``start_interval`` is dropped when there is no start period.

    Docker only uses it within the start period (as does Harbor's own loop),
    and it requires Docker Engine 25+.
    """
    mock_task = _make_healthcheck_task(HealthcheckConfig(command="test -f /ready"))

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

    healthcheck = result.services["main"].healthcheck
    assert healthcheck is not None
    # Harbor's HealthcheckConfig defaults.
    assert healthcheck.interval == "5s"
    assert healthcheck.timeout == "30s"
    assert healthcheck.start_period == "0s"
    assert healthcheck.start_interval is None
    assert healthcheck.retries == 3


def test_healthcheck_fractional_seconds_render_as_whole_milliseconds():
    """Fractional seconds become ``ms``: Inspect's duration parser is integer-only.

    ``"1.5s"`` would parse as ``1s`` and ``"2.0s"`` as ``0s``, skewing the
    ``compose up --wait`` timeout Inspect derives from the healthcheck.
    """
    mock_task = _make_healthcheck_task(
        HealthcheckConfig(
            command="test -f /ready",
            interval_sec=1.5,
            timeout_sec=0.25,
            start_period_sec=2.0,
            start_interval_sec=0.5,
        )
    )

    with patch("pathlib.Path.exists", return_value=False):
        result = harbor_to_compose_config(mock_task)

    healthcheck = result.services["main"].healthcheck
    assert healthcheck is not None
    assert healthcheck.interval == "1500ms"
    assert healthcheck.timeout == "250ms"
    assert healthcheck.start_period == "2s"
    assert healthcheck.start_interval == "500ms"


def test_healthcheck_mapped_on_compose_yaml_default_service():
    """A task.toml healthcheck reaches the default service of a task's own compose."""
    mock_task = _make_healthcheck_task(HealthcheckConfig(command="test -f /ready"))
    compose_yaml = """
services:
  main:
    image: python:3.11
    x-default: true
  helper:
    image: redis:7
"""

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=compose_yaml)),
    ):
        mock_exists.side_effect = lambda: True
        result = harbor_to_compose_config(mock_task)

    healthcheck = result.services["main"].healthcheck
    assert healthcheck is not None
    assert healthcheck.test == ["CMD-SHELL", "test -f /ready"]
    # Sidecars keep their own (absent) healthcheck.
    assert result.services["helper"].healthcheck is None


def test_healthcheck_does_not_overwrite_one_declared_in_compose_yaml(
    caplog: pytest.LogCaptureFixture,
):
    """A compose-declared healthcheck wins, and the conflict is warned about."""
    mock_task = _make_healthcheck_task(HealthcheckConfig(command="test -f /ready"))
    compose_yaml = """
services:
  default:
    image: python:3.11
    healthcheck:
      test: ["CMD", "pg_isready"]
      retries: 7
"""

    with (
        patch("pathlib.Path.exists") as mock_exists,
        patch("builtins.open", mock_open(read_data=compose_yaml)),
    ):
        mock_exists.side_effect = lambda: True
        with caplog.at_level("WARNING", logger="inspect_harbor._harbor.converters"):
            result = harbor_to_compose_config(mock_task)
    assert (
        "healthcheck-task" in caplog.text
        and "ignoring the task.toml one" in caplog.text
    )

    healthcheck = result.services["default"].healthcheck
    assert healthcheck is not None
    assert healthcheck.test == ["CMD", "pg_isready"]
    assert healthcheck.retries == 7


def _write_compose_task(
    tmp_path: Path,
    compose_yaml: str,
    docker_image: str | None = None,
    task_env: dict[str, str] | None = None,
) -> Mock:
    """A task whose environment dir holds ``compose_yaml`` and a Dockerfile."""
    env_dir = tmp_path / "environment"
    env_dir.mkdir()
    (env_dir / "docker-compose.yaml").write_text(compose_yaml, encoding="utf-8")
    (env_dir / "Dockerfile").write_text("FROM python:3.12\n", encoding="utf-8")
    mock_task = Mock()
    mock_task.name = "compose-task"
    mock_task.paths = Mock()
    mock_task.paths.environment_dir = env_dir
    mock_task.config.environment = Mock()
    mock_task.config.environment.cpus = None
    mock_task.config.environment.memory_mb = None
    mock_task.config.environment.gpus = 0
    mock_task.config.environment.gpu_types = None
    mock_task.config.environment.healthcheck = None
    mock_task.config.environment.network_mode = "public"
    mock_task.config.environment.docker_image = docker_image
    mock_task.config.environment.env = task_env or {}
    mock_task.config.verifier.env = {}
    return mock_task


@pytest.mark.parametrize(
    "main_yaml,docker_image,expect_build_context,expect_image,expect_command",
    [
        # Overlay-style task: main declares only what it adds.
        (
            "    depends_on: [db]\n",
            None,
            True,
            "hb",
            ["sh", "-c", "sleep infinity"],
        ),
        # Same with a prebuilt image: Harbor's prebuilt overlay applies.
        (
            "    depends_on: [db]\n",
            "ghcr.io/acme/env:1",
            False,
            "ghcr.io/acme/env:1",
            ["sh", "-c", "sleep infinity"],
        ),
        # A build that names only the Dockerfile picks up the context.
        (
            "    build:\n      dockerfile: Dockerfile.main\n",
            None,
            True,
            "hb",
            ["sh", "-c", "sleep infinity"],
        ),
        # An image with no build names the tag for the build the overlay
        # supplies; it does not replace the build.
        (
            "    image: ${MAIN_IMAGE_NAME}\n    depends_on: [db]\n",
            None,
            True,
            "hb",
            ["sh", "-c", "sleep infinity"],
        ),
        (
            "    image: acme/agent:dev\n    command: tail -f /dev/null\n",
            None,
            True,
            "acme/agent:dev",
            "tail -f /dev/null",
        ),
        # With a prebuilt image the overlay has no build to give.
        (
            "    image: acme/agent:dev\n    command: tail -f /dev/null\n",
            "ghcr.io/acme/env:1",
            False,
            "acme/agent:dev",
            "tail -f /dev/null",
        ),
    ],
)
def test_compose_yaml_main_completed_like_harbor_overlay(
    tmp_path: Path,
    main_yaml: str,
    docker_image: str | None,
    expect_build_context: bool,
    expect_image: str,
    expect_command: list[str] | str,
):
    """``main`` gets Harbor's base overlay defaults where the task omits them.

    Harbor layers ``docker-compose-build.yaml`` (or ``-prebuilt.yaml``) under
    every task compose file, so ``main`` may declare only ``depends_on`` or
    ``environment`` and still get an image or build context and the
    ``sleep infinity`` keep-alive. Task values always win.
    """
    compose_yaml = f"services:\n  main:\n{main_yaml}  db:\n    image: postgres:16\n"
    mock_task = _write_compose_task(tmp_path, compose_yaml, docker_image=docker_image)

    main = harbor_to_compose_config(
        mock_task, compose_allow=frozenset({"image-tags"})
    ).services["main"]

    if expect_build_context:
        assert isinstance(main.build, ComposeBuild)
        assert main.build.context == str(tmp_path / "environment")
    else:
        assert main.build is None
    assert main.image == (_hb(mock_task) if expect_image == "hb" else expect_image)
    assert main.command == expect_command
    if "dockerfile" in main_yaml:
        assert isinstance(main.build, ComposeBuild)
        assert main.build.dockerfile == "Dockerfile.main"


def test_compose_yaml_image_only_main_without_dockerfile_is_left_as_written(
    tmp_path: Path,
):
    """An image-only ``main`` gets no build when the task has no Dockerfile.

    There is nothing to build, so the image is one to pull, as in a compose
    file written for Inspect.
    """
    compose_yaml = "services:\n  main:\n    image: python:3.11\n"
    mock_task = _write_compose_task(tmp_path, compose_yaml)
    (tmp_path / "environment" / "Dockerfile").unlink()

    main = harbor_to_compose_config(mock_task).services["main"]

    assert main.build is None
    assert main.image == "python:3.11"


def test_compose_yaml_main_pinned_by_digest_is_left_as_written(tmp_path: Path):
    """An image-only ``main`` pinned by digest gets no build.

    A digest names content that already exists, and a build cannot be tagged
    with one, so the image stays one to pull even with a Dockerfile present.
    """
    image = "python@sha256:" + "a" * 64
    compose_yaml = f"services:\n  main:\n    image: {image}\n"
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    main = harbor_to_compose_config(mock_task).services["main"]

    assert main.build is None
    assert main.image == image


@pytest.mark.parametrize(
    "environment_yaml",
    [
        "",
        "    environment:\n      - FOO=from-compose\n      - BARE\n",
        "    environment:\n      FOO: from-compose\n      BARE:\n",
    ],
    ids=["absent", "list", "mapping"],
)
def test_compose_yaml_main_receives_task_env(tmp_path: Path, environment_yaml: str):
    """``[environment].env`` reaches ``main`` and wins over the compose file.

    Harbor writes the task env as an override that comes after the task's
    compose file, so a shared key takes the task.toml value.
    """
    compose_yaml = (
        f"services:\n  main:\n    image: ${{MAIN_IMAGE_NAME}}\n{environment_yaml}"
    )
    mock_task = _write_compose_task(
        tmp_path, compose_yaml, task_env={"FOO": "from-toml", "API_KEY": "k"}
    )

    main = harbor_to_compose_config(
        mock_task, host_env_allow=frozenset({"BARE"})
    ).services["main"]

    expected: dict[str, str | None] = {"FOO": "from-toml", "API_KEY": "k"}
    if environment_yaml:
        expected["BARE"] = None
    assert main.environment == expected


@pytest.mark.parametrize(
    "services_yaml,expected_default",
    [
        ("  main:\n    image: ${MAIN_IMAGE_NAME}\n  helper:\n    image: b\n", "main"),
        ("  helper:\n    image: b\n  main:\n    image: ${MAIN_IMAGE_NAME}\n", "main"),
        ("  default:\n    image: a\n  helper:\n    image: b\n", None),
        ("  app:\n    image: a\n  db:\n    image: b\n", "main"),
    ],
    ids=["main-first", "main-second", "named-default", "sidecars-only"],
)
def test_compose_yaml_default_service_flagged_for_inspect(
    tmp_path: Path, services_yaml: str, expected_default: str | None
):
    """The agent's service is marked ``x-default`` unless it is named ``default``.

    Inspect's Docker provider fails a project with neither, and Harbor's
    convention is ``main``.
    """
    mock_task = _write_compose_task(tmp_path, f"services:\n{services_yaml}")

    services = harbor_to_compose_config(mock_task).services

    flagged = [name for name, svc in services.items() if svc.x_default]
    assert flagged == ([expected_default] if expected_default else [])


@pytest.mark.parametrize(
    "services_yaml",
    ["services:\n  app:\n    image: a\n  db:\n    image: b\n", "services: {}\n"],
    ids=["sidecars-only", "no-services"],
)
@pytest.mark.parametrize("docker_image", [None, "registry.example/agent:1"])
def test_compose_yaml_without_agent_service_gets_main(
    tmp_path: Path, services_yaml: str, docker_image: str | None
):
    """A compose file that declares no agent service runs the agent in ``main``.

    Harbor's base overlay defines ``main`` under every task's compose file, so
    a file that declares only sidecars still gets a ``main`` built from the
    task's Dockerfile, or pulled from ``[environment].docker_image``. The
    declared services stay as written.
    """
    mock_task = _write_compose_task(tmp_path, services_yaml, docker_image=docker_image)
    declared = list(yaml.safe_load(services_yaml)["services"])

    services = harbor_to_compose_config(mock_task).services

    assert set(services) == {"main", *declared}
    main = services["main"]
    assert main.x_default is True
    assert main.command == ["sh", "-c", "sleep infinity"]
    assert main.init is True
    if docker_image:
        assert main.build is None
        assert main.image == docker_image
    else:
        assert isinstance(main.build, ComposeBuild)
        assert main.build.context == str(tmp_path / "environment")
    for name in declared:
        assert not services[name].x_default
        assert services[name].build is None
        assert services[name].command is None


@pytest.mark.parametrize(
    "services_yaml",
    ["services:\n  app:\n    image: a\n  db:\n    image: b\n", "services: {}\n"],
    ids=["sidecars-only", "no-services"],
)
def test_compose_yaml_without_agent_service_or_image_fails_at_load(
    tmp_path: Path, services_yaml: str
):
    """With no Dockerfile and no ``docker_image`` there is nothing to run ``main`` from."""
    mock_task = _write_compose_task(tmp_path, services_yaml)
    (tmp_path / "environment" / "Dockerfile").unlink()

    with pytest.raises(ValueError, match="'compose-task'.*no `main` service"):
        harbor_to_compose_config(mock_task)


@pytest.mark.parametrize(
    "services_yaml,agent",
    [
        ("  default:\n    image: a\n  helper:\n    image: b\n", "default"),
        (
            "  helper:\n    image: b\n    x-default: true\n  db:\n    image: c\n",
            "helper",
        ),
    ],
    ids=["named-default", "x-default"],
)
def test_compose_yaml_written_for_inspect_gets_no_main(
    tmp_path: Path, services_yaml: str, agent: str
):
    """A ``default`` or ``x-default`` service is the agent's, so no ``main`` is added.

    That holds with no Dockerfile in the task as well.
    """
    mock_task = _write_compose_task(tmp_path, f"services:\n{services_yaml}")
    (tmp_path / "environment" / "Dockerfile").unlink()

    services = harbor_to_compose_config(mock_task).services

    assert "main" not in services
    assert services[agent].image in ("a", "b")
    assert services[agent].command is None


def test_compose_yaml_host_log_mounts_become_named_volumes(tmp_path: Path):
    """``HOST_*_PATH`` mounts turn into project-scoped named volumes.

    Harbor binds per-trial host directories there. We may not be on the Docker
    host at all, so the mounts become named volumes: shared between the
    services of one sample, private to it, and removed with the project.
    Volumes the task declares itself are kept.
    """
    compose_yaml = """\
services:
  verifier:
    image: verifier:1
    volumes:
      - ${HOST_VERIFIER_LOGS_PATH}:${ENV_VERIFIER_LOGS_PATH}
  main:
    image: ${MAIN_IMAGE_NAME}
    volumes:
      - ${HOST_VERIFIER_LOGS_PATH}:${ENV_VERIFIER_LOGS_PATH}
      - ${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}
      - scratch:/scratch
volumes:
  scratch:
"""
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    result = harbor_to_compose_config(mock_task)

    assert result.services["main"].volumes == [
        "harbor-verifier-logs:/logs/verifier",
        "harbor-agent-logs:/logs/agent",
        "scratch:/scratch",
    ]
    assert result.services["verifier"].volumes == [
        "harbor-verifier-logs:/logs/verifier"
    ]
    assert result.volumes is not None
    assert set(result.volumes) == {
        "scratch",
        "harbor-verifier-logs",
        "harbor-agent-logs",
    }


@pytest.mark.parametrize(
    "services_yaml,agent_service",
    [
        ("  default:\n    image: a\n  helper:\n    image: b\n", "default"),
        ("  app:\n    image: a\n  db:\n    image: b\n", "main"),
        ("  main:\n    image: a\n  default:\n    image: b\n", "default"),
    ],
    ids=["named-default", "sidecars-only", "default-beats-main"],
)
def test_compose_yaml_task_env_follows_agent_service(
    tmp_path: Path, services_yaml: str, agent_service: str
):
    """``[environment].env`` goes to whichever service the agent runs in.

    Harbor injects it into ``main`` because ``main`` is always its agent
    service; compose files written for Inspect may call that service
    something else, and the env must not silently vanish for them.
    """
    mock_task = _write_compose_task(
        tmp_path, f"services:\n{services_yaml}", task_env={"FOO": "from-toml"}
    )

    services = harbor_to_compose_config(mock_task).services

    with_env = [name for name, svc in services.items() if svc.environment]
    assert with_env == [agent_service]
    assert services[agent_service].environment == {"FOO": "from-toml"}


@pytest.mark.parametrize(
    "type_yaml", ["type: bind", "type: volume", "read_only: false"]
)
def test_compose_yaml_long_form_host_log_mount_becomes_named_volume(
    tmp_path: Path, type_yaml: str
):
    """A long-form ``HOST_*`` mount is declared as a named volume too.

    Whatever type it was written with, or with none, it comes out as a volume
    mount with no ``bind`` block.
    """
    compose_yaml = f"""\
services:
  main:
    image: ${{MAIN_IMAGE_NAME}}
    volumes:
      - {type_yaml}
        source: ${{HOST_VERIFIER_LOGS_PATH}}
        target: ${{ENV_VERIFIER_LOGS_PATH}}
        bind:
          create_host_path: true
"""
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    result = harbor_to_compose_config(mock_task)

    (mount,) = result.services["main"].volumes or []
    assert not isinstance(mount, str)
    assert (mount.type, mount.source, mount.target) == (
        "volume",
        "harbor-verifier-logs",
        "/logs/verifier",
    )
    # Options of the bind it used to be do not belong on a volume mount.
    assert mount.bind is None
    assert result.volumes == {"harbor-verifier-logs": {}}


@pytest.mark.parametrize(
    "options,expected",
    [
        (":ro,Z,rslave", "harbor-agent-logs:/logs/agent:ro"),
        (":z", "harbor-agent-logs:/logs/agent"),
        (":rshared", "harbor-agent-logs:/logs/agent"),
        (":rw,nocopy", "harbor-agent-logs:/logs/agent:rw,nocopy"),
        ("", "harbor-agent-logs:/logs/agent"),
    ],
)
def test_compose_yaml_short_form_host_log_mount_loses_bind_options(
    tmp_path: Path, options: str, expected: str
):
    """A short-form ``HOST_*`` mount keeps only the options a volume takes.

    The SELinux label and the propagation mode describe the bind it used to
    be. Compose reads them into the mount's ``bind`` block whatever the mount
    turns out to be, so they are removed; ``ro``, ``rw`` and ``nocopy`` stay.
    """
    compose_yaml = (
        "services:\n  main:\n    image: ${MAIN_IMAGE_NAME}\n    volumes:\n"
        f'      - "${{HOST_AGENT_LOGS_PATH}}:${{ENV_AGENT_LOGS_PATH}}{options}"\n'
    )
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    result = harbor_to_compose_config(mock_task)

    assert result.services["main"].volumes == [expected]
    assert result.volumes == {"harbor-agent-logs": {}}


@pytest.mark.parametrize(
    "main_yaml,sidecar_mount,expected_main_volumes",
    [
        (
            "    depends_on: [sidecar]\n",
            "      - ${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}\n",
            ["harbor-agent-logs:/logs/agent"],
        ),
        (
            "    depends_on: [sidecar]\n",
            "      - type: bind\n        source: ${HOST_AGENT_LOGS_PATH}\n"
            "        target: /srv/state\n",
            ["harbor-agent-logs:/logs/agent"],
        ),
        (
            "    volumes:\n      - ${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}:ro\n",
            "      - ${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}\n",
            ["harbor-agent-logs:/logs/agent:ro"],
        ),
        (
            "    volumes:\n      - scratch:/logs/agent/\n      - scratch:/data\n",
            "      - ${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}\n",
            ["scratch:/data", "harbor-agent-logs:/logs/agent"],
        ),
        (
            "    volumes:\n      - ${HOST_VERIFIER_LOGS_PATH}:${ENV_VERIFIER_LOGS_PATH}\n",
            "      - scratch:/scratch\n",
            ["harbor-verifier-logs:/logs/verifier"],
        ),
    ],
    ids=[
        "main-declares-none",
        "sidecar-long-form-elsewhere",
        "main-already-mounts-it",
        "main-has-another-mount-there",
        "only-main-mounts-one",
    ],
)
def test_compose_yaml_log_volume_a_sidecar_mounts_reaches_main(
    tmp_path: Path,
    main_yaml: str,
    sidecar_mount: str,
    expected_main_volumes: list[str],
):
    """A log volume another service mounts is mounted in the agent's ``main``.

    Harbor mounts the trial's log directories into ``main`` for every task, in
    an override applied after the task's file, so a sidecar shares them with
    the agent and the verifier even when ``main`` declares no mount, and a
    mount ``main`` has at the same path gives way. A log volume no other
    service mounts is not added.
    """
    compose_yaml = (
        f"services:\n  sidecar:\n    image: ${{MAIN_IMAGE_NAME}}\n    volumes:\n"
        f"{sidecar_mount}  main:\n    image: ${{MAIN_IMAGE_NAME}}\n{main_yaml}"
        "volumes:\n  scratch:\n"
    )
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    result = harbor_to_compose_config(mock_task)

    assert result.services["main"].volumes == expected_main_volumes


def test_compose_yaml_log_volume_not_added_to_an_agent_service_that_is_not_main(
    tmp_path: Path,
):
    """Only ``main`` stands on Harbor's overlay; ``default`` is left as written."""
    compose_yaml = (
        "services:\n  default:\n    image: python:3.11\n"
        "  sidecar:\n    image: python:3.11\n    volumes:\n"
        "      - ${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}\n"
    )
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    result = harbor_to_compose_config(mock_task)

    assert result.services["default"].volumes is None
    assert result.services["sidecar"].volumes == ["harbor-agent-logs:/logs/agent"]


def test_compose_yaml_host_log_subpath_mount_dropped_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """A subpath of a ``HOST_*`` directory is not translated: drop, warn."""
    compose_yaml = """\
services:
  main:
    image: ${MAIN_IMAGE_NAME}
    volumes:
      - ${HOST_ARTIFACTS_PATH}/out:/out
      - ${HOST_ARTIFACTS_PATH}:${ENV_ARTIFACTS_PATH}
"""
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    with caplog.at_level("WARNING", logger="inspect_harbor._harbor.converters"):
        result = harbor_to_compose_config(mock_task)

    assert result.services["main"].volumes == ["harbor-artifacts:/logs/artifacts"]
    assert result.volumes == {"harbor-artifacts": {}}
    assert "harbor-artifacts/out" in caplog.text
    assert "compose-task" in caplog.text
    assert "service 'main'" in caplog.text


@pytest.mark.parametrize(
    "mount_yaml,expected",
    [
        (
            "      - ${HOST_VERIFIER_LOGS_PATH}/:/logs/verifier:ro\n",
            "harbor-verifier-logs:/logs/verifier:ro",
        ),
        (
            "      - ${HOST_AGENT_LOGS_PATH}/.:/logs/agent\n",
            "harbor-agent-logs:/logs/agent",
        ),
        (
            "      - type: bind\n"
            "        source: ${HOST_ARTIFACTS_PATH}/\n"
            "        target: /out\n"
            "        read_only: true\n",
            {
                "type": "volume",
                "source": "harbor-artifacts",
                "target": "/out",
                "read_only": True,
            },
        ),
    ],
    ids=["trailing-slash", "trailing-dot", "long-form-trailing-slash"],
)
def test_compose_yaml_host_log_mount_spelled_with_trailing_separator(
    tmp_path: Path, mount_yaml: str, expected: str | dict[str, Any]
):
    """``HOST_*/`` and ``HOST_*/.`` name the whole directory, not a subpath.

    Against Harbor's host directory all three spellings bind the same
    directory, so all three become the same named volume; a volume name with
    the separator left on is one compose does not know.
    """
    compose_yaml = f"services:\n  main:\n    image: ${{MAIN_IMAGE_NAME}}\n    volumes:\n{mount_yaml}"
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    result = harbor_to_compose_config(mock_task)

    (mount,) = result.services["main"].volumes or []
    if not isinstance(mount, str):
        mount = mount.model_dump(exclude_none=True)
    assert mount == expected
    source = expected.split(":")[0] if isinstance(expected, str) else expected["source"]
    assert result.volumes == {source: {}}


@pytest.mark.parametrize(
    "compose_yaml,docker_image,expected_hashes",
    [
        ("services:\n  default:\n    image: alpine\n", None, 0),
        (
            "services:\n  default:\n    image: alpine\n"
            "    environment:\n      - DATA_DIR=${CONTEXT_DIR}\n",
            None,
            0,
        ),
        (None, "ghcr.io/acme/env:1", 0),
        (
            "services:\n  main:\n    depends_on: [db]\n"
            "  db:\n    build: ./db\n"
            "  cache:\n    image: ${MAIN_IMAGE_NAME}\n",
            None,
            1,
        ),
    ],
    ids=[
        "image-only-compose",
        "image-only-with-substitution",
        "prebuilt-image",
        "builds-and-reference",
    ],
)
def test_environment_dir_hashed_only_when_a_tag_is_needed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    compose_yaml: str | None,
    docker_image: str | None,
    expected_hashes: int,
):
    """The image tag is derived when a service needs it, and then once.

    The hash reads every file under ``environment/``. A task that builds
    nothing and never names ``${MAIN_IMAGE_NAME}`` has no use for it, so files
    there that have nothing to do with the sandbox are not read.
    """
    mock_task = _write_compose_task(tmp_path, compose_yaml or "", docker_image)
    if compose_yaml is None:
        (tmp_path / "environment" / "docker-compose.yaml").unlink()
    calls: list[Path] = []

    def counting_hash(environment_dir: Path, **kwargs: Any) -> str:
        calls.append(environment_dir)
        return environment_content_hash(environment_dir, **kwargs)

    monkeypatch.setattr(
        "inspect_harbor._harbor.converters.environment_content_hash", counting_hash
    )

    harbor_to_compose_config(mock_task)

    assert len(calls) == expected_hashes


@pytest.mark.parametrize("with_compose", [True, False], ids=["compose", "dockerfile"])
def test_unresolvable_task_env_names_task_and_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_compose: bool
):
    """An unset, allowed ``${VAR}`` in ``[environment].env`` fails with the task named.

    Both branches resolve the env at construction time, and neither compose
    files without ``${`` references nor Dockerfile-only tasks used to say
    which task was missing what.
    """
    monkeypatch.delenv("REVIEW_MISSING_KEY", raising=False)
    mock_task = _write_compose_task(
        tmp_path,
        "services:\n  main:\n    image: python:3.11\n",
        task_env={"API_KEY": "${REVIEW_MISSING_KEY}"},
    )
    if not with_compose:
        (tmp_path / "environment" / "docker-compose.yaml").unlink()

    with pytest.raises(ValueError, match=r"'compose-task'.*REVIEW_MISSING_KEY"):
        harbor_to_compose_config(
            mock_task, host_env_allow=frozenset({"REVIEW_MISSING_KEY"})
        )


def test_compose_yaml_hashes_environment_once(tmp_path: Path):
    """The environment directory is hashed once, however many services build."""
    compose_yaml = """\
services:
  verifier:
    build:
      context: ${CONTEXT_DIR}
      dockerfile: Dockerfile_verifier
  main:
    build:
      context: ${CONTEXT_DIR}
    image: ${MAIN_IMAGE_NAME}
"""
    mock_task = _write_compose_task(tmp_path, compose_yaml)
    calls: list[Path] = []

    def counting_hash(environment_dir: Path, **kwargs: Any) -> str:
        calls.append(environment_dir)
        return environment_content_hash(environment_dir, **kwargs)

    with patch(
        "inspect_harbor._harbor.converters.environment_content_hash", counting_hash
    ):
        result = harbor_to_compose_config(mock_task)

    assert len(calls) == 1
    assert result.services["main"].image == _hb(mock_task)
    assert result.services["verifier"].image == _hb(mock_task, "verifier")


@pytest.mark.parametrize(
    "build_yaml,expected",
    [
        ("    build: ./sub\n", "{env}/sub"),
        ("    build:\n      context: .\n", "{env}"),
        (
            "    build:\n      context: ./sub\n      dockerfile: Dockerfile\n",
            "{env}/sub",
        ),
        ("    build:\n      dockerfile: Dockerfile.db\n", "{env}"),
        # With no drive letter this is not an absolute path on a Windows
        # host, and Compose reads it there under its project directory.
        (
            "    build:\n      context: /srv/db\n",
            "{env}/srv/db" if sys.platform == "win32" else "/srv/db",
        ),
        ("    build:\n      context: ${DB_CONTEXT_UNSET}\n", "${DB_CONTEXT_UNSET}"),
        ("    build: https://example.com/db.git\n", "https://example.com/db.git"),
        ("    build: git@example.com:db/db.git\n", "git@example.com:db/db.git"),
        ("    build: ~/db/../db-context\n", "~/db/../db-context"),
    ],
    ids=[
        "string-form",
        "dot",
        "subdirectory",
        "no-context",
        "absolute",
        "unresolved-variable",
        "url",
        "git-remote",
        "home",
    ],
)
def test_compose_yaml_relative_build_context_resolves_in_environment_dir(
    tmp_path: Path, build_yaml: str, expected: str
):
    """A relative build context names a path inside the task's environment dir.

    Harbor runs compose with the environment directory as the project
    directory. Inspect stores the generated compose file elsewhere and resolves
    a relative context against the working directory, so the converter has to
    hand it an absolute one for every service, not only ``main``.
    """
    compose_yaml = (
        f"services:\n  main:\n    image: ${{MAIN_IMAGE_NAME}}\n  db:\n{build_yaml}"
    )
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    build = (
        harbor_to_compose_config(
            mock_task,
            compose_allow=frozenset({"host-binds"}),
            host_env_allow=frozenset({"DB_CONTEXT_UNSET"}),
        )
        .services["db"]
        .build
    )

    context = build if isinstance(build, str) else build.context if build else None
    if expected.startswith("{env}"):
        expected = os.path.normpath(
            expected.replace("{env}", str(tmp_path / "environment"))
        )
    assert context == expected


_KEEP_ALIVE = ["sh", "-c", "sleep infinity"]


@pytest.mark.parametrize(
    "main_yaml,expected_command,expected_init",
    [
        ("    depends_on: [db]\n", _KEEP_ALIVE, True),
        ("    init: false\n", _KEEP_ALIVE, False),
        ("    init: null\n", _KEEP_ALIVE, None),
        ("    command: tail -f /dev/null\n", "tail -f /dev/null", None),
        ("    command: null\n", None, None),
        ("    command: []\n", [], None),
    ],
    ids=[
        "keep-alive-supplied",
        "task-sets-init",
        "task-clears-init",
        "task-sets-command",
        "task-clears-command",
        "task-empties-command",
    ],
)
def test_compose_yaml_main_keep_alive_runs_under_init(
    tmp_path: Path,
    main_yaml: str,
    expected_command: list[str] | str | None,
    expected_init: bool | None,
):
    """The keep-alive the converter supplies runs under an init process.

    As PID 1 it would ignore SIGTERM, and every sample would wait out Docker's
    stop timeout at teardown. A task that sets ``init`` or its own command is
    left as written, and so is one that writes ``command: null``: in Harbor
    that clears the overlay's keep-alive, so the image's own command runs.
    """
    compose_yaml = f"services:\n  main:\n{main_yaml}  db:\n    image: postgres:16\n"
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    main = harbor_to_compose_config(mock_task).services["main"]

    assert main.command == expected_command
    assert main.init is expected_init


@pytest.mark.parametrize(
    "agent_yaml,agent_service",
    [
        ("  default:\n    image: python:3.11\n", "default"),
        ("  app:\n    image: python:3.11\n    x-default: true\n", "app"),
    ],
    ids=["named-default", "x-default"],
)
def test_compose_yaml_main_beside_the_agent_service_is_left_as_written(
    tmp_path: Path, agent_yaml: str, agent_service: str
):
    """Only the agent's service gets the overlay defaults.

    A compose file written for Inspect can run the agent in ``default`` or an
    ``x-default`` service and still have a service called ``main``. That one
    is an ordinary sidecar: giving it the keep-alive would replace the command
    its image starts with.
    """
    compose_yaml = f"services:\n{agent_yaml}  main:\n    image: nginx:1.27\n"
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    services = harbor_to_compose_config(mock_task).services

    assert services["main"].model_dump(exclude_none=True) == {"image": "nginx:1.27"}
    assert [name for name, svc in services.items() if svc.x_default] == (
        [] if agent_service == "default" else [agent_service]
    )


@pytest.mark.parametrize(
    "agent_name,agent_extra",
    [("default", ""), ("app", "    x-default: true\n")],
    ids=["named-default", "x-default"],
)
def test_compose_yaml_sidecar_called_main_keeps_its_own_image_tag(
    tmp_path: Path, agent_name: str, agent_extra: str
):
    """Only the agent's ``main`` is tagged with the ``${MAIN_IMAGE_NAME}`` name.

    A sidecar called ``main`` that builds from its own directory is a
    different image from the one the agent's service names with
    ``${MAIN_IMAGE_NAME}``; under one tag, one build would replace the other.
    """
    compose_yaml = (
        f"services:\n  {agent_name}:\n    build: .\n"
        f"    image: ${{MAIN_IMAGE_NAME}}\n{agent_extra}"
        "  main:\n    build: ./worker\n"
    )
    mock_task = _write_compose_task(tmp_path, compose_yaml)

    services = harbor_to_compose_config(mock_task).services

    assert services[agent_name].image == _hb(mock_task)
    assert services["main"].image == _hb(mock_task, "main")


def test_task_env_is_part_of_the_sample_sandbox_configuration():
    """``[environment].env`` values travel in the sample's sandbox configuration.

    Inspect records that configuration with every sample of the eval log, so
    this is the behaviour ``docs/tasks.qmd`` describes.
    """
    task_dir = Path(__file__).parent / "fixtures" / "overlay_task"

    sample = harbor_task_to_sample(HarborTask(task_dir))

    assert isinstance(sample.sandbox, SandboxEnvironmentSpec)
    assert isinstance(sample.sandbox.config, ComposeConfig)
    environment = sample.sandbox.config.services["main"].environment
    assert isinstance(environment, dict)
    assert environment["TASK_ONLY"] == "task-toml"


def test_overlay_task_fixture_converts_to_a_runnable_project():
    """The overlay fixture, as the oracle runs it.

    Its compose file lists a sidecar first and gives ``main`` only
    ``depends_on``, ``environment`` and one of the two ``HOST_*`` mounts the
    sidecar has. The converted project must name ``main`` as the agent's
    service, build both images from inside the environment directory, let
    ``task.toml`` win the shared variable, and share both log volumes between
    the services.
    """
    task_dir = Path(__file__).parent / "fixtures" / "overlay_task"
    env_dir = task_dir / "environment"

    config = harbor_to_compose_config(HarborTask(task_dir))

    assert list(config.services) == ["sidecar", "main"]
    main, sidecar = config.services["main"], config.services["sidecar"]
    assert main.x_default is True
    assert main.build == ComposeBuild(context=str(env_dir))
    assert main.command == ["sh", "-c", "sleep infinity"]
    assert main.environment == {
        "GREETING": "from-task-toml",
        "COMPOSE_ONLY": "compose",
        "TASK_ONLY": "task-toml",
    }
    assert sidecar.build == str(env_dir / "sidecar")
    assert main.volumes == sidecar.volumes
    assert sidecar.volumes == [
        "harbor-verifier-logs:/logs/verifier",
        "harbor-agent-logs:/logs/agent",
    ]
    assert config.volumes == {"harbor-agent-logs": {}, "harbor-verifier-logs": {}}

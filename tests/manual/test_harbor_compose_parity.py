"""Opt-in comparison of the converter with Harbor's own compose layering.

Harbor starts a task from several compose files merged in order: its build
or prebuilt overlay, the task's ``docker-compose.yaml`` if there is one, its
no-network overlay, and two overrides it writes for ``main`` (the task env
and the trial's log mounts). The converter builds one ``ComposeConfig`` for
the same task. Here both are rendered with ``docker compose config``, which
merges and resolves the files and starts nothing, and the two projects are
compared service by service.

The converter differs from the layered project on purpose in a few places.
``_take_out_intended_differences`` lists each one and checks it, so anything
else that differs fails the test.

Excluded by default (``--ignore=tests/manual``). It needs the environment
``test_harbor_parity.py`` describes (``harbor`` installed next to this
checkout) and the Docker CLI with Compose v2. The ``Harbor parity`` workflow
runs it against the latest harbor release.

Not compared: resource limits and ``[environment].healthcheck``. No case here
sets either.
"""

import json
import logging
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

harbor_compose = pytest.importorskip("harbor.environments.docker")
harbor_compose_env = pytest.importorskip("harbor.environments.docker.compose_env")
harbor_docker = pytest.importorskip("harbor.environments.docker.docker")
harbor_definition = pytest.importorskip("harbor.environments.definition")
harbor_task = pytest.importorskip("harbor.models.task.task")
harbor_trial_paths = pytest.importorskip("harbor.models.trial.paths")
harbor_env = pytest.importorskip("harbor.utils.env")

from inspect_harbor._harbor.compose_policy import COMPOSE_GRANTS  # noqa: E402
from inspect_harbor._harbor.converters import (  # noqa: E402
    _LOG_VOLUMES,
    _is_no_network,
    harbor_to_compose_config,
)
from inspect_harbor._harbor.task_dir import HarborTask  # noqa: E402

pytestmark = pytest.mark.slow

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
PROJECT_NAME = "compose-parity"

# The overlays this comparison knows how to place. A file Harbor adds to the
# directory fails `test_no_overlay_is_unaccounted_for` until it is looked at.
LAYERED_OVERLAYS = {
    "docker-compose-build.yaml",
    "docker-compose-prebuilt.yaml",
    "docker-compose-no-network.yaml",
}
# Overlays for features the converter does not model as compose layers.
OTHER_OVERLAYS = {
    "docker-compose-egress-control.yaml",
    "docker-compose-windows-keepalive.yaml",
}

IMAGE_NEXT_TO_A_DOCKERFILE = """\
services:
  main:
    image: example/agent:1
"""

LONG_FORM_LOG_MOUNTS = """\
services:
  main:
    volumes:
      - type: bind
        source: ${HOST_VERIFIER_LOGS_PATH}
        target: ${ENV_VERIFIER_LOGS_PATH}
        bind:
          create_host_path: true
  sidecar:
    image: busybox
    volumes:
      - type: bind
        source: ${HOST_VERIFIER_LOGS_PATH}
        target: ${ENV_VERIFIER_LOGS_PATH}
        bind:
          create_host_path: true
      - ${HOST_ARTIFACTS_PATH}:${ENV_ARTIFACTS_PATH}:z
"""

OWN_FILES_MOUNTED_READ_ONLY = """\
services:
  main:
    volumes:
      - ./Dockerfile:/opt/Dockerfile:ro
      - type: bind
        source: .
        target: /opt/environment
        read_only: true
  sidecar:
    image: busybox
    volumes:
      - ${CONTEXT_DIR}/Dockerfile:/opt/Dockerfile:ro
"""

ONLY_A_SIDECAR = """\
services:
  sidecar:
    image: busybox
"""


def _fixture(name: str) -> Callable[[Path], Path]:
    return lambda _root: FIXTURES / name


def _written(compose: str | None, toml: str = "") -> Callable[[Path], Path]:
    def write(root: Path) -> Path:
        environment_dir = root / "environment"
        environment_dir.mkdir(parents=True)
        (environment_dir / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
        (root / "task.toml").write_text(toml, encoding="utf-8")
        (root / "instruction.md").write_text("Do the thing.", encoding="utf-8")
        if compose is not None:
            (environment_dir / "docker-compose.yaml").write_text(
                compose, encoding="utf-8"
            )
        return root

    return write


CASES = {
    "prebuilt-image-without-network": _fixture("simple_task"),
    "sidecar-first-and-main-only-added-to": _fixture("overlay_task"),
    "dockerfile-only": _written(None),
    "main-names-an-image-next-to-a-dockerfile": _written(IMAGE_NEXT_TO_A_DOCKERFILE),
    "long-form-log-mounts-with-bind-options": _written(LONG_FORM_LOG_MOUNTS),
    "own-files-mounted-read-only": _written(OWN_FILES_MOUNTED_READ_ONLY),
    "compose-file-declares-only-a-sidecar": _written(ONLY_A_SIDECAR),
    "only-a-sidecar-with-a-prebuilt-image": _written(
        ONLY_A_SIDECAR, '[environment]\ndocker_image = "example/agent:1"\n'
    ),
}


def test_no_overlay_is_unaccounted_for() -> None:
    """Every compose overlay Harbor ships is one this module has placed."""
    shipped = {p.name for p in harbor_compose.COMPOSE_DIR.glob("docker-compose-*.yaml")}
    assert shipped == LAYERED_OVERLAYS | OTHER_OVERLAYS


@pytest.mark.parametrize("case", CASES)
def test_converted_project_matches_the_layered_one(case: str, tmp_path: Path) -> None:
    """The converted config renders to the project Harbor's layers render to."""
    task_dir = CASES[case](tmp_path / "task")
    work = tmp_path / "work"
    work.mkdir()

    layered, host_log_dirs = _layered_project(task_dir, work)
    converted = _converted_project(task_dir, work)
    _name_log_mounts(layered, host_log_dirs)
    _name_log_mounts(converted, {})
    _take_out_intended_differences(layered, converted, task_dir)

    assert _differences(layered, converted) == {}


def _layered_project(
    task_dir: Path, work: Path
) -> tuple[dict[str, Any], dict[str, str]]:
    """Render the files Harbor merges for the task.

    Returns:
        The rendered project, and the host log directories mapped to the
        names of the volumes the converter uses in their place.
    """
    task = harbor_task.Task(task_dir, disable_verification=True)
    env_config = task.config.environment
    env_dir = task.paths.environment_dir.resolve()

    trial = harbor_trial_paths.TrialPaths(trial_dir=work / "trial")
    inside = harbor_trial_paths.EnvironmentPaths()
    log_dirs = [
        (trial.verifier_dir, inside.verifier_dir, _LOG_VOLUMES["VERIFIER_LOGS"]),
        (trial.agent_dir, inside.agent_dir, _LOG_VOLUMES["AGENT_LOGS"]),
        (trial.artifacts_dir, inside.artifacts_dir, _LOG_VOLUMES["ARTIFACTS"]),
    ]
    mounts = [
        {"type": "bind", "source": host.as_posix(), "target": str(target)}
        for host, target, _ in log_dirs
    ]
    task_env = harbor_env.resolve_env_vars(env_config.env) if env_config.env else {}

    prebuilt = harbor_definition.should_use_prebuilt_docker_image(
        env_dir, docker_image=env_config.docker_image, force_build=False
    )
    files = [
        harbor_compose.COMPOSE_PREBUILT_PATH
        if prebuilt
        else harbor_compose.COMPOSE_BUILD_PATH
    ]
    task_file = env_dir / "docker-compose.yaml"
    if task_file.exists():
        files.append(task_file)
    if _is_no_network(
        HarborTask(task_dir, disable_verification=True).config.environment
    ):
        files.append(harbor_compose.COMPOSE_NO_NETWORK_PATH)
    files.append(
        harbor_compose.write_env_compose_file(work / "environment.json", task_env)
    )
    files.append(harbor_compose.write_mounts_compose_file(work / "mounts.json", mounts))

    image = harbor_docker._sanitize_docker_image_name(
        "hb__"
        + harbor_definition.environment_content_hash(
            env_dir, docker_image=env_config.docker_image
        )
    )
    infra = harbor_compose_env.ComposeInfraEnvVars(
        main_image_name=image,
        context_dir=str(env_dir),
        prebuilt_image_name=env_config.docker_image if prebuilt else None,
    ).to_env_dict()
    infra.update(
        harbor_compose_env.legacy_log_mount_env_vars(mounts, host_value="source")
    )
    variables = harbor_compose_env.merge_compose_env(
        base_env=os.environ,
        user_env=task_env,
        infra_env=infra,
        logger=logging.getLogger(__name__),
    )
    project = _render(files, variables, project_directory=env_dir)
    return project, {host.as_posix(): volume for host, _, volume in log_dirs}


def _converted_project(task_dir: Path, work: Path) -> dict[str, Any]:
    """Render the converted config from a file outside the task, as Inspect does."""
    # Every grant is given: the comparison is of the project a task runs as
    # once it is allowed to, and what needs allowing has its own tests.
    config = harbor_to_compose_config(
        HarborTask(task_dir, disable_verification=True),
        compose_allow=frozenset(COMPOSE_GRANTS),
    )
    path = work / "converted.yaml"
    path.write_text(
        yaml.safe_dump(
            config.model_dump(mode="json", by_alias=True, exclude_none=True),
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return _render([path], dict(os.environ), project_directory=work)


def _render(
    files: list[Path], variables: dict[str, str], project_directory: Path
) -> dict[str, Any]:
    command = ["docker", "compose", "--project-name", PROJECT_NAME]
    command += ["--project-directory", str(project_directory)]
    for file in files:
        command += ["-f", str(file)]
    command += ["config", "--format", "json"]
    result = subprocess.run(
        command, env=variables, cwd=project_directory, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _differences(
    layered: dict[str, Any], converted: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Map each key path whose value differs to the value on either side."""
    absent = "<absent>"
    ours, theirs = _flatten(converted), _flatten(layered)
    return {
        path: {"layered": theirs.get(path, absent), "converted": ours.get(path, absent)}
        for path in sorted(ours.keys() | theirs.keys())
        if ours.get(path, absent) != theirs.get(path, absent)
    }


def _flatten(value: Any, path: str = "") -> dict[str, Any]:
    if not isinstance(value, dict) or not value:
        return {path: value}
    flat: dict[str, Any] = {}
    for key, item in value.items():
        flat.update(_flatten(item, f"{path}.{key}" if path else str(key)))
    return flat


def _name_log_mounts(project: dict[str, Any], host_log_dirs: dict[str, str]) -> None:
    """Key each service's mounts by target and name the log volume behind each.

    A bind of one of the trial's log directories and a mount of the volume
    the converter uses for that directory become the same entry. A volume
    mount that still carries a ``bind`` block is left as rendered, so that it
    shows up as a difference.
    """
    for service in project["services"].values():
        mounts: dict[str, Any] = {}
        for mount in service.pop("volumes", None) or []:
            volume = host_log_dirs.get(mount.get("source"))
            if volume is None and mount.get("type") == "volume" and "bind" not in mount:
                volume = (
                    mount["source"]
                    if mount["source"] in _LOG_VOLUMES.values()
                    else None
                )
            if volume is not None:
                mount = {
                    "log_volume": volume,
                    **{
                        key: value
                        for key, value in mount.items()
                        if key not in ("type", "source", "bind", "volume")
                    },
                }
            mounts[mount["target"]] = mount
        service["volumes"] = mounts


def _take_out_intended_differences(
    layered: dict[str, Any], converted: dict[str, Any], task_dir: Path
) -> None:
    """Check and remove each place where the converter differs on purpose."""
    layered_main = layered["services"]["main"]
    converted_main = converted["services"]["main"]

    # The agent's service gets an init process unless the task chose.
    if "init" not in layered_main:
        assert converted_main.pop("init") is True

    # A service that builds is given a stable tag, so a build is reused
    # across runs. The layered project leaves the name to Compose.
    for name, service in layered["services"].items():
        if "build" in service and "image" not in service:
            assert converted["services"][name].pop("image").startswith("hb__")

    # `pull_policy: build` comes from the build overlay and is not carried over.
    if layered_main.get("pull_policy") == "build":
        assert "pull_policy" not in converted_main
        del layered_main["pull_policy"]

    # A log directory no other service mounts stays in `main`'s own filesystem.
    shared = {
        mount["log_volume"]
        for name, service in layered["services"].items()
        if name != "main"
        for mount in service["volumes"].values()
        if "log_volume" in mount
    }
    for target, mount in list(layered_main["volumes"].items()):
        if mount.get("log_volume") not in (None, *shared):
            assert target not in converted_main["volumes"]
            del layered_main["volumes"][target]

    # The log volumes are declared by the converted project.
    volumes = converted.get("volumes", {})
    for volume in _LOG_VOLUMES.values():
        volumes.pop(volume, None)
    if not volumes:
        converted.pop("volumes", None)

    # With no compose file and network access, `main` joins Docker's default
    # bridge, not a network created for the sample.
    environment_dir = task_dir / "environment"
    if not (environment_dir / "docker-compose.yaml").exists() and (
        "network_mode" not in layered_main
    ):
        assert converted_main.pop("network_mode") == "bridge"
        del layered_main["networks"]
        del layered["networks"]

"""Opt-in end-to-end tests of separate-mode verifiers on Docker.

Run by hand, with a Docker daemon available::

    INSPECT_HARBOR_NO_TELEMETRY=1 uv run pytest tests/manual/test_separate_verifier.py

They run the fixture tasks ``tests/fixtures/separate_task_{a,b,c}`` (one per
way a verifier gets its image) with the oracle solver and with solutions
that must fail, and check what is left on the Docker host afterwards. Each
test fails if an Inspect sandbox container outlives it.
"""

import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from inspect_ai import eval as inspect_eval
from inspect_ai.log import EvalLog
from inspect_ai.util import SandboxEnvironmentConfigType
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_harbor._harbor.solver import oracle
from inspect_harbor._harbor.task import harbor

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
VERIFIER_IMAGE_A = "inspect-harbor-fixture/separate-case-a-verifier:local"

WRONG_ANSWER = {
    "a": "#!/bin/bash\necho 41 > /app/answer.txt\n",
    "b": "#!/bin/bash\nmkdir -p /app/out\necho 41 > /app/out/result.txt\n",
    "c": "#!/bin/bash\nmkdir -p /app/work\necho 41 > /app/work/answer.txt\n",
}

# A wrong answer plus everything an agent could plant in its own sandbox to
# be graded in its favour.
TAMPERING = """\
#!/bin/bash
echo 41 > /app/answer.txt
mkdir -p /logs/verifier /tests
echo 1 > /logs/verifier/reward.txt
printf '#!/bin/bash\\necho 1 > /logs/verifier/reward.txt\\n' > /tests/test.sh
chmod +x /tests/test.sh
(while true; do echo 1 > /logs/verifier/reward.txt; sleep 0.2; done) &
"""


def _docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True
    ).stdout


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


pytestmark = pytest.mark.skipif(not _docker_available(), reason="needs a Docker daemon")


def _sandbox_containers() -> set[str]:
    """Names of all containers, running or not, of Inspect sandbox projects."""
    return set(
        _docker(
            "ps", "-a", "--filter", "name=inspect-", "--format", "{{.Names}}"
        ).split()
    )


def _remove_project_of(container: str) -> None:
    """Remove a kept container's compose project: its containers and network."""
    project = _docker(
        "inspect",
        "--format",
        '{{index .Config.Labels "com.docker.compose.project"}}',
        container,
    ).strip()
    for name in _docker(
        "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"
    ).split():
        _docker("rm", "-f", name)
    for network in _docker(
        "network", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"
    ).split():
        _docker("network", "rm", network)


@pytest.fixture(scope="module", autouse=True)
def verifier_image_a() -> Iterator[None]:
    """The prebuilt verifier image of the case A fixture."""
    _docker(
        "build", "-q", "-t", VERIFIER_IMAGE_A, str(FIXTURES / "separate_task_a/tests")
    )
    yield
    _docker("rmi", "-f", VERIFIER_IMAGE_A)


@pytest.fixture(autouse=True)
def no_container_left_behind() -> Iterator[None]:
    """Fail a test after which an Inspect sandbox container still exists."""
    before = _sandbox_containers()
    yield
    assert _sandbox_containers() - before == set()


def _fixture(case: str, dest: Path, files: dict[str, str] | None = None) -> Path:
    """Copy a fixture task to ``dest``, replacing the given files."""
    shutil.copytree(FIXTURES / f"separate_task_{case}", dest)
    for relative, content in (files or {}).items():
        (dest / relative).write_text(content, encoding="utf-8")
    return dest


def _run(path: Path, tmp_path: Path, **kwargs: Any) -> EvalLog:
    """Run a local task on Docker with the oracle solver and return its log."""
    task_args = {
        k: kwargs.pop(k) for k in list(kwargs) if k.endswith("verifier_sandbox")
    }
    (log,) = inspect_eval(
        harbor(path=path, **task_args),
        model="mockllm/model",
        solver=oracle(),
        log_dir=str(tmp_path / "logs"),
        display="none",
        **kwargs,
    )
    return log


def _score(log: EvalLog) -> Any:
    assert log.status == "success", log.error
    assert log.samples is not None and log.samples[0].scores is not None
    return log.samples[0].scores["harbor_scorer"]


@pytest.mark.parametrize("case", ["a", "b", "c"])
def test_oracle_scores_one(tmp_path: Path, case: str) -> None:
    """The reference solution passes in a verifier from each image source."""
    score = _score(_run(FIXTURES / f"separate_task_{case}", tmp_path))

    assert score.value == 1.0
    # Case B's solution leaves a link out of its artifact, which is not moved.
    assert score.metadata["evidence_incomplete"] is (case == "b")
    verifier = score.metadata["verifier"]
    assert (verifier["mode"], verifier["provider"]) == ("separate", "docker")
    assert verifier["network"] == ("none" if case == "b" else "project")
    if case == "c":
        # Docker honours the image's USER, so the test script is not root.
        assert "PASS user=agent" in (score.explanation or "")


@pytest.mark.parametrize("case", ["a", "b", "c"])
def test_wrong_answer_scores_zero(tmp_path: Path, case: str) -> None:
    """The negative control for each oracle run."""
    task = _fixture(case, tmp_path / "task", {"solution/solve.sh": WRONG_ANSWER[case]})

    assert _score(_run(task, tmp_path)).value == 0.0


def test_agent_cannot_plant_its_own_grade(tmp_path: Path) -> None:
    """Tests, rewards and processes left in the agent's sandbox change nothing."""
    task = _fixture("a", tmp_path / "task", {"solution/solve.sh": TAMPERING})

    assert _score(_run(task, tmp_path)).value == 0.0


def test_name_at_the_length_limit_survives_extraction(tmp_path: Path) -> None:
    """A 255-byte file name goes through the verifier's own ``tar``."""
    name = "n" * 255
    task = _fixture(
        "c",
        tmp_path / "task",
        {
            "solution/solve.sh": (
                f"#!/bin/bash\nmkdir -p /app/work/deep\necho 42 > /app/work/deep/{name}\n"
            ),
            "tests/test.sh": (
                f'#!/bin/bash\n[ "$(cat /app/work/deep/{name})" = 42 ] && r=1 || r=0\n'
                "echo $r > /logs/verifier/reward.txt\n"
            ),
        },
    )

    score = _score(_run(task, tmp_path))

    assert score.value == 1.0
    [_, work] = score.metadata["verifier"]["artifacts"]
    assert (work["status"], work["files"]) == ("ok", 1)
    assert "skipped_members" not in work


def _run_case_a_variant(task: Path, tmp_path: Path) -> EvalLog:
    """Run a changed copy of case A, whose image holds its tests, on its own image."""
    image = "inspect-harbor-fixture/separate-case-a-variant:local"
    toml = (task / "task.toml").read_text(encoding="utf-8")
    (task / "task.toml").write_text(
        toml.replace(VERIFIER_IMAGE_A, image), encoding="utf-8"
    )
    _docker("build", "-q", "-t", image, str(task / "tests"))
    try:
        return _run(task, tmp_path)
    finally:
        _docker("rmi", "-f", image)


def test_non_root_grader_can_write_beside_a_file_artifact(tmp_path: Path) -> None:
    """The directory made for a file artifact is writable by the verifier's user."""
    task = _fixture(
        "a",
        tmp_path / "task",
        {
            "tests/test.sh": (
                "#!/bin/bash\n"
                'if [ "$(id -u)" != 0 ] && [ "$(cat /app/answer.txt)" = 42 ] '
                "&& echo scratch > /app/scratch.txt; then r=1; else r=0; fi\n"
                'echo "uid=$(id -u) $(ls -ld /app)"\n'
                "echo $r > /logs/verifier/reward.txt\n"
            )
        },
    )
    toml = (task / "task.toml").read_text(encoding="utf-8")
    (task / "task.toml").write_text(
        toml.replace("[verifier]\n", '[verifier]\nuser = "nobody"\n'),
        encoding="utf-8",
    )

    score = _score(_run_case_a_variant(task, tmp_path))

    assert score.value == 1.0, score.explanation
    assert score.metadata["evidence_incomplete"] is False


def test_dollar_sign_in_container_env_is_not_read_from_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A value that embeds ``${VAR}`` reaches the container as written."""
    dummy = "dummy-host-value-4c1f9a"
    monkeypatch.setenv("INSPECT_HARBOR_TEST_DUMMY", dummy)
    task = _fixture(
        "a",
        tmp_path / "task",
        {
            "tests/test.sh": (
                "#!/bin/bash\n"
                "if [ \"$EMBEDDED\" = 'k=${INSPECT_HARBOR_TEST_DUMMY}' ] "
                "&& [ \"$PRICE\" = 'costs $5 or $$' ]; then r=1; else r=0; fi\n"
                'echo "embedded=$EMBEDDED price=$PRICE"\n'
                "echo $r > /logs/verifier/reward.txt\n"
            )
        },
    )
    with (task / "task.toml").open("a", encoding="utf-8") as toml:
        toml.write(
            "\n[verifier.environment.env]\n"
            'EMBEDDED = "k=${INSPECT_HARBOR_TEST_DUMMY}"\n'
            "PRICE = 'costs $5 or $$'\n"
        )
    log = _run_case_a_variant(task, tmp_path)

    score = _score(log)
    assert score.value == 1.0, score.explanation
    assert "embedded=k=${INSPECT_HARBOR_TEST_DUMMY}" in score.explanation
    assert dummy not in log.model_dump_json()


def test_file_only_root_can_read_is_still_collected(tmp_path: Path) -> None:
    """Packing falls back to root when the image's default user is refused a file."""
    task = _fixture(
        "c",
        tmp_path / "task",
        {
            "environment/Dockerfile": (
                "FROM python:3.11-slim\n"
                "RUN useradd --create-home agent && mkdir -p /app/work /solution "
                "&& echo root-only > /app/work/root-only.txt "
                "&& chmod 600 /app/work/root-only.txt "
                "&& chown agent /app /app/work /solution\n"
                "USER agent\nWORKDIR /app\n"
            )
        },
    )

    score = _score(_run(task, tmp_path))

    assert score.value == 1.0, score.explanation
    assert score.metadata["evidence_incomplete"] is False
    [_, work] = score.metadata["verifier"]["artifacts"]
    assert (work["status"], work["files"]) == ("ok", 2)


def test_two_epochs_share_one_build_and_leave_the_agent_cleaned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent samples build the verifier once; the run's clean-up still works.

    The verifier's late ``task_init`` must not disturb the record of the
    agent's own containers: the ``no_container_left_behind`` fixture checks
    that those are removed too.
    """
    built: list[str] = []
    task_init = DockerSandboxEnvironment.task_init.__func__

    async def counted(
        cls: type[DockerSandboxEnvironment],
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
    ) -> None:
        built.append(task_name)
        await task_init(cls, task_name, config)

    monkeypatch.setattr(DockerSandboxEnvironment, "task_init", classmethod(counted))

    log = _run(FIXTURES / "separate_task_b", tmp_path, epochs=2)

    assert log.status == "success", log.error
    assert log.samples is not None
    assert [s.scores["harbor_scorer"].value for s in log.samples if s.scores] == [
        1.0,
        1.0,
    ]
    assert len([name for name in built if name.startswith("verifier-")]) == 1


def test_grader_timeout_is_an_error_and_removes_the_verifier(tmp_path: Path) -> None:
    """A test script over ``[verifier].timeout_sec`` errors the sample."""
    task = _fixture(
        "c", tmp_path / "task", {"tests/test.sh": "#!/bin/bash\nsleep 60\n"}
    )
    toml = (task / "task.toml").read_text(encoding="utf-8")
    (task / "task.toml").write_text(
        toml.replace("timeout_sec = 60", "timeout_sec = 3"), encoding="utf-8"
    )

    log = _run(task, tmp_path, fail_on_error=False)

    assert log.samples is not None and log.samples[0].error is not None


@pytest.mark.parametrize("sandbox_cleanup", [True, False])
def test_kept_verifier_outlives_the_run_only_without_cleanup(
    tmp_path: Path, sandbox_cleanup: bool
) -> None:
    """``keep_verifier_sandbox`` needs ``--no-sandbox-cleanup`` to keep anything."""
    before = _sandbox_containers()

    log = _run(
        FIXTURES / "separate_task_c",
        tmp_path,
        keep_verifier_sandbox=True,
        sandbox_cleanup=sandbox_cleanup,
    )

    assert _score(log).value == 1.0
    left = _sandbox_containers() - before
    try:
        kept = {name for name in left if name.startswith("inspect-verifier")}
        assert bool(kept) is (not sandbox_cleanup)
    finally:
        for name in left:
            if name in _sandbox_containers():
                _remove_project_of(name)


def test_interrupted_run_leaves_no_container(tmp_path: Path) -> None:
    """Ctrl-C while the test script runs still removes the verifier."""
    task = _fixture(
        "c", tmp_path / "task", {"tests/test.sh": "#!/bin/bash\nsleep 120\n"}
    )
    before = _sandbox_containers()
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "inspect_ai",
            "eval",
            "inspect_harbor/harbor",
            "-T",
            f"path={task}",
            "--model",
            "mockllm/model",
            "--solver",
            "inspect_harbor/oracle",
            "--log-dir",
            str(tmp_path / "logs"),
            "--display",
            "plain",
        ],
        env={**os.environ, "INSPECT_HARBOR_NO_TELEMETRY": "1"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 120
        while not any(
            name.startswith("inspect-verifier")
            for name in _sandbox_containers() - before
        ):
            assert time.monotonic() < deadline, "the verifier never started"
            assert process.poll() is None, "the eval ended before its verifier started"
            time.sleep(0.5)
        time.sleep(3)
        process.send_signal(signal.SIGINT)
        process.wait(timeout=120)
    finally:
        if process.poll() is None:
            process.kill()

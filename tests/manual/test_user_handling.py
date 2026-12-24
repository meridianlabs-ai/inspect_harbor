"""Opt-in end-to-end checks of the user a task's agent runs as.

A task can name the user its agent runs as (``[agent].user``). Each test here
writes a small task, runs it in a real sandbox with ``harbor()`` and looks at
what happened inside: who a tool call ran as, and the score.

No model is needed. The default agent is driven by ``mockllm`` with one
scripted tool call followed by ``submit``; the oracle runs the task's own
``solve.sh``.

Excluded by default (``--ignore=tests/manual``). It needs the Docker CLI with
Compose v2 and network access to build an image from ``python:3.11-slim``:

    uv run pytest tests/manual/test_user_handling.py

``INSPECT_HARBOR_TEST_SANDBOX`` names another sandbox provider to run the same
tasks on (``modal`` or ``daytona``, with ``inspect-sandboxes`` installed and
the provider's credentials in the environment).
"""

import os
import shutil
import textwrap
from pathlib import Path
from typing import Any

import pytest
from inspect_ai import eval as inspect_eval
from inspect_ai.log import EvalSample
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.solver import Solver
from inspect_harbor._harbor.solver import oracle
from inspect_harbor._harbor.task import harbor

SANDBOX = os.environ.get("INSPECT_HARBOR_TEST_SANDBOX", "docker")

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(
        SANDBOX == "docker" and shutil.which("docker") is None, reason="needs Docker"
    ),
]

MODEL = "mockllm/model"

# An image with bash and python3, a non-root user ``agent`` (uid 4242) that
# owns ``/app``, and a file only root can read. It has no ``sudo``.
DOCKERFILE_NO_SUDO = """\
FROM python:3.11-slim
RUN useradd --create-home --shell /bin/bash --uid 4242 agent \\
    && mkdir -p /app && chown agent:agent /app
RUN printf 'the-secret\\n' > /root/secret.txt \\
    && chmod 700 /root && chmod 600 /root/secret.txt
WORKDIR /app
"""

# The same image with ``sudo``, which one provider needs for a user switch.
DOCKERFILE = (
    DOCKERFILE_NO_SUDO
    + """\
RUN apt-get update && apt-get install -y --no-install-recommends sudo \\
    && rm -rf /var/lib/apt/lists/*
"""
)

# The same image, with ``agent`` as the user every command runs as by default.
DOCKERFILE_USER_AGENT = DOCKERFILE + "USER agent\n"

# The same image with ``agent`` also in the group ``staff`` (gid 50). The
# directories the oracle and the scorer write to are made here, open to every
# user, because a non-root default user cannot make them.
DOCKERFILE_OPEN_DIRS = (
    DOCKERFILE
    + """\
RUN usermod --append --groups staff agent \\
    && mkdir -p /solution /tests /logs/verifier /logs/agent /logs/artifacts \\
    && chmod -R 1777 /solution /tests /logs /app
"""
)

# Added to an image: ``PATH`` then finds every program in ``/usr/bin`` but Bash.
BASH_OFF_PATH = """\
RUN mkdir /opt/nobash && for f in /usr/bin/*; do \\
      [ "$(basename "$f")" = bash ] || ln -s "$f" /opt/nobash/; done
ENV PATH=/usr/local/bin:/opt/nobash
"""

# An image with no Bash: BusyBox ``sh`` and ``id``, and the user ``agent``.
DOCKERFILE_NO_BASH = """\
FROM alpine:3.20
RUN adduser -D -u 4242 agent && mkdir -p /app && chown agent /app
WORKDIR /app
"""

# Passes whatever the agent did.
TEST_ALWAYS_PASSES = """\
#!/bin/sh
mkdir -p /logs/verifier
echo 1 > /logs/verifier/reward.txt
"""

# Passes when /app/identity.txt holds the identity given as ``{expected}``.
TEST_IDENTITY_IS = """\
#!/bin/bash
mkdir -p /logs/verifier
if grep -qxF '{expected}' /app/identity.txt 2>/dev/null; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
"""

# Passes when /app/whoami.txt names ``agent``.
TEST_WHOAMI_IS_AGENT = """\
#!/bin/bash
mkdir -p /logs/verifier
if grep -qx agent /app/whoami.txt 2>/dev/null; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
"""

# Passes when /app/result.txt holds the root-only secret.
TEST_RESULT_IS_SECRET = """\
#!/bin/bash
mkdir -p /logs/verifier
if cmp -s /app/result.txt /root/secret.txt; then
  echo 1 > /logs/verifier/reward.txt
else
  echo 0 > /logs/verifier/reward.txt
fi
"""


def _write_task(
    root: Path,
    *,
    toml: str = "",
    dockerfile: str = DOCKERFILE,
    solve: str = "#!/bin/bash\nid -un > /app/whoami.txt\n",
    test: str = TEST_WHOAMI_IS_AGENT,
) -> Path:
    """Write a task directory under ``root`` and return it."""
    task_dir = root / "user-task"
    for sub in ("environment", "solution", "tests"):
        (task_dir / sub).mkdir(parents=True)
    (task_dir / "environment" / "Dockerfile").write_text(dockerfile, encoding="utf-8")
    (task_dir / "task.toml").write_text(textwrap.dedent(toml), encoding="utf-8")
    (task_dir / "instruction.md").write_text("Do the thing.\n", encoding="utf-8")
    (task_dir / "solution" / "solve.sh").write_text(solve, encoding="utf-8")
    (task_dir / "tests" / "test.sh").write_text(test, encoding="utf-8")
    return task_dir


def _run(
    task_dir: Path,
    tmp_path: Path,
    *,
    tool: str | None = None,
    arguments: dict[str, Any] | None = None,
    solver: Solver | None = None,
) -> EvalSample:
    """Run the task once and return its sample.

    With ``tool``, the default agent makes that one tool call and submits.
    With ``solver``, that solver replaces the default agent.
    """
    outputs = []
    if tool is not None:
        outputs.append(ModelOutput.for_tool_call(MODEL, tool, arguments or {}))
    outputs.append(ModelOutput.for_tool_call(MODEL, "submit", {"answer": "done"}))
    log = inspect_eval(
        harbor(path=str(task_dir), sandbox_env_name=SANDBOX),
        model=get_model(MODEL, custom_outputs=outputs),
        solver=solver,
        display="none",
        log_dir=str(tmp_path / "logs"),
        fail_on_error=False,
    )[0]
    assert log.samples, f"eval produced no samples (status {log.status}: {log.error})"
    return log.samples[0]


def _tool_output(sample: EvalSample) -> str:
    """The last line of the sample's first tool result.

    A provider may put a line of its own before the command's output.
    """
    for message in sample.messages:
        if message.role == "tool" and message.function != "submit":
            lines = message.text.strip().splitlines()
            return lines[-1] if lines else ""
    raise AssertionError("the sample has no tool result")


def _score(sample: EvalSample) -> float:
    """The sample's score, failing with the sample's error when it has none."""
    assert sample.error is None, f"sample errored: {sample.error.message}"
    assert sample.scores, "sample has no score"
    value = sample.scores["harbor_scorer"].value
    assert isinstance(value, int | float)
    return float(value)


@pytest.mark.parametrize(
    ("toml", "dockerfile", "tool", "arguments", "expected"),
    [
        pytest.param(
            '[agent]\nuser = "agent"\n',
            DOCKERFILE,
            "bash",
            {"command": "id -un"},
            "agent",
            id="bash-named-user",
        ),
        pytest.param(
            '[agent]\nuser = "agent"\n',
            DOCKERFILE,
            "python",
            {"code": "import os; print(os.getuid())"},
            "4242",
            id="python-named-user",
        ),
        pytest.param(
            "[agent]\nuser = 4242\n",
            DOCKERFILE,
            "bash",
            {"command": "id -u"},
            "4242",
            id="bash-numeric-uid",
        ),
        pytest.param(
            '[agent]\nuser = "4242:4242"\n',
            DOCKERFILE,
            "bash",
            {"command": 'echo "$(id -u):$(id -g)"'},
            "4242:4242",
            marks=pytest.mark.skipif(
                SANDBOX != "docker", reason="a `uid:gid` user is only run on Docker"
            ),
            id="bash-uid-and-gid",
        ),
        pytest.param(
            "",
            DOCKERFILE,
            "bash",
            {"command": "id -un"},
            "root",
            id="bash-no-user-set",
        ),
        pytest.param(
            '[agent]\nuser = "root"\n',
            DOCKERFILE_NO_SUDO,
            "bash",
            {"command": "id -un"},
            "root",
            id="bash-user-the-image-already-runs-as",
        ),
        pytest.param(
            '[agent]\nuser = "root"\n',
            DOCKERFILE_USER_AGENT,
            "bash",
            {"command": "id -un"},
            "root",
            marks=pytest.mark.skipif(
                SANDBOX == "daytona",
                reason="the image's user has no right to `sudo` there",
            ),
            id="bash-root-over-image-user",
        ),
        pytest.param(
            "",
            DOCKERFILE_USER_AGENT,
            "bash",
            {"command": "id -un"},
            "agent",
            marks=pytest.mark.skipif(
                SANDBOX == "modal", reason="Modal runs every image as root"
            ),
            id="bash-image-user-only",
        ),
    ],
)
def test_default_agent_tool_runs_as_the_agent_user(
    tmp_path: Path,
    toml: str,
    dockerfile: str,
    tool: str,
    arguments: dict[str, Any],
    expected: str,
) -> None:
    """A tool call runs as ``[agent].user``, or as the image's user without one."""
    task_dir = _write_task(tmp_path, toml=toml, dockerfile=dockerfile)

    sample = _run(task_dir, tmp_path, tool=tool, arguments=arguments)

    assert _tool_output(sample) == expected


def test_default_agent_and_oracle_run_as_the_same_user(tmp_path: Path) -> None:
    """The reference solution and the default agent write files as one user."""
    task_dir = _write_task(tmp_path, toml='[agent]\nuser = "agent"\n')

    oracle_sample = _run(task_dir, tmp_path, solver=oracle())
    agent_sample = _run(
        task_dir,
        tmp_path,
        tool="bash",
        arguments={"command": "id -un > /app/whoami.txt"},
    )

    assert (_score(oracle_sample), _score(agent_sample)) == (1.0, 1.0)


@pytest.mark.skipif(SANDBOX != "docker", reason="the expected ids are Docker's")
@pytest.mark.parametrize(
    ("image_user", "toml", "expected"),
    [
        pytest.param(
            "USER agent:staff\n",
            '[agent]\nuser = "agent"\n',
            "4242:4242:4242 50",
            id="image-user-with-another-group",
        ),
        pytest.param(
            "USER agent:agent\n",
            '[agent]\nuser = "agent"\n',
            "4242:4242:4242 50",
            id="image-user-without-its-other-groups",
        ),
        pytest.param(
            "USER 1001:2000\n",
            "[agent]\nuser = 1001\n",
            "1001:0:0",
            id="image-user-with-no-account",
        ),
        pytest.param(
            "RUN echo 'exit 23' > /etc/boom.sh\nENV BASH_ENV=/etc/boom.sh\n",
            '[agent]\nuser = "agent"\n\n[solution.env]\nBASH_ENV = "/dev/null"\n\n'
            '[verifier.env]\nBASH_ENV = "/dev/null"\n',
            "4242:4242:4242 50",
            id="image-bash-startup-file-that-exits",
        ),
        pytest.param(
            "ENV SSH_CLIENT=1\n"
            "RUN rm /home/agent/.profile && echo 'exit 23' > /home/agent/.bashrc\n",
            '[agent]\nuser = "agent"\n',
            "4242:4242:4242 50",
            id="user-bashrc-that-exits",
        ),
        pytest.param(
            BASH_OFF_PATH,
            '[agent]\nuser = "agent"\n\n[solution.env]\nPATH = "/usr/bin:/bin"\n',
            "4242:4242:4242 50",
            id="bash-only-on-the-solution-path",
        ),
    ],
)
def test_oracle_runs_with_the_ids_a_switch_to_the_agent_user_gives(
    tmp_path: Path, image_user: str, toml: str, expected: str
) -> None:
    """The solution gets the user, group and groups of a switch to ``[agent].user``.

    That holds when the image already runs as that user with other groups,
    when the image's own Bash setup would end a plain ``bash -c``, and when
    only the solution's environment finds Bash.
    """
    task_dir = _write_task(
        tmp_path,
        toml=toml,
        dockerfile=DOCKERFILE_OPEN_DIRS + image_user,
        solve='#!/bin/bash\necho "$(id -u):$(id -g):$(id -G)" > /app/identity.txt\n',
        test=TEST_IDENTITY_IS.format(expected=expected),
    )

    sample = _run(task_dir, tmp_path, solver=oracle())

    assert _score(sample) == 1.0


@pytest.mark.skipif(SANDBOX != "docker", reason="this image is only run on Docker")
def test_default_agent_runs_in_an_image_without_bash(tmp_path: Path) -> None:
    """The sample is scored: a tool call fails there, as it does without a user."""
    task_dir = _write_task(
        tmp_path,
        toml='[agent]\nuser = "agent"\n',
        dockerfile=DOCKERFILE_NO_BASH,
        test=TEST_ALWAYS_PASSES,
    )

    sample = _run(task_dir, tmp_path, tool="bash", arguments={"command": "id -un"})

    assert "bash" in _tool_output(sample)
    assert _score(sample) == 1.0


def test_default_agent_cannot_read_what_the_task_locks_to_root(tmp_path: Path) -> None:
    """A file only root can read stays unread by an agent the task runs as non-root."""
    task_dir = _write_task(
        tmp_path,
        toml='[agent]\nuser = "agent"\n\n[verifier]\nuser = "root"\n',
        test=TEST_RESULT_IS_SECRET,
    )

    sample = _run(
        task_dir,
        tmp_path,
        tool="bash",
        arguments={"command": "cat /root/secret.txt > /app/result.txt; echo exit=$?"},
    )

    assert _tool_output(sample) == "exit=1"
    assert _score(sample) == 0.0


@pytest.mark.parametrize(
    ("toml", "dockerfile"),
    [
        pytest.param(
            '[agent]\nuser = "nobody-here"\n', DOCKERFILE, id="user-not-in-the-image"
        ),
        pytest.param(
            '[agent]\nuser = "agent"\n',
            DOCKERFILE_NO_SUDO,
            marks=pytest.mark.skipif(
                SANDBOX != "daytona", reason="only Daytona needs `sudo` for a switch"
            ),
            id="no-sudo-in-the-image",
        ),
    ],
)
@pytest.mark.parametrize(
    "solver",
    [pytest.param(None, id="default-agent"), pytest.param(oracle(), id="oracle")],
)
def test_agent_user_the_sandbox_cannot_switch_to_fails_the_sample(
    tmp_path: Path, toml: str, dockerfile: str, solver: Solver | None
) -> None:
    """The sample errors before any model call and names the setting."""
    task_dir = _write_task(tmp_path, toml=toml, dockerfile=dockerfile)

    sample = _run(
        task_dir, tmp_path, tool="bash", arguments={"command": "id -un"}, solver=solver
    )

    assert sample.error is not None
    assert "[agent].user" in sample.error.message
    assert [event for event in sample.events if event.event == "model"] == []

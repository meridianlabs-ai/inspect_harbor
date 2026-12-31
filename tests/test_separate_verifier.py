"""End-to-end tests of separate-mode scoring, on a provider that runs locally."""

import ast
import asyncio
import contextvars
import json
import logging
import shutil
import stat
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, override
from unittest.mock import Mock

import inspect_harbor
import pytest
from helpers import (
    FAKE_PROVIDER,
    NEEDS_POSIX_HOST,
    PASS_IF_ANSWER_IS_42,
    FakeProvider,
    make_separate_task,
)
from inspect_ai import eval
from inspect_ai._util.registry import RegistryInfo
from inspect_ai.event import InfoEvent, SandboxEvent, SpanBeginEvent
from inspect_ai.log import EvalLog
from inspect_ai.log._transcript import init_transcript, transcript
from inspect_ai.scorer import Target
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import (
    ExecResult,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    sandbox,
    sandboxenv,
)
from inspect_ai.util._sandbox.context import (
    sandbox_default_context_var,
    sandbox_environments_context_var,
    sandbox_with_environments_context_var,
)
from inspect_harbor._harbor import verifier_sandbox
from inspect_harbor._harbor.artifact_transfer import VerifierEnvironmentError
from inspect_harbor._harbor.sandbox_utils import (
    HOST_ENV_ALLOW_METADATA_KEY,
    HostEnvNotAllowedError,
)
from inspect_harbor._harbor.scorer import harbor_scorer
from inspect_harbor._harbor.task import harbor
from inspect_harbor._harbor.verifier_plan import (
    ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR,
    REFUSAL_RELATIVE_ARTIFACT,
    VERIFIER_PLAN_METADATA_KEY,
)
from inspect_harbor._harbor.verifier_sandbox import ProviderPolicy

JUDGE_KEY = "sk-judge-0123456789abcdef"
ENV_KEY = "sk-environment-fedcba9876543210"

# Passes only when both host values arrived, prints them, and names a metric
# after one: every channel the scorer has to scrub.
KEYS_TEST_SH = f"""\
#!/bin/sh
echo "judge=$JUDGE_KEY env=$ENV_KEY mode=$MODE"
if [ "$JUDGE_KEY" = {JUDGE_KEY} ] && [ "$ENV_KEY" = {ENV_KEY} ]; then
  printf '{{"reward": 1, "%s": 2}}' "$JUDGE_KEY" > "$SANDBOX_ROOT/logs/verifier/reward.json"
else
  echo 0 > "$SANDBOX_ROOT/logs/verifier/reward.txt"
fi
"""


@sandboxenv(name="harbor_fake_unsupported")
class _UnsupportedProvider(FakeProvider):
    """A provider that separate verifiers do not run on."""


@pytest.fixture(autouse=True)
def provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A clean fake provider on the supported list."""
    FakeProvider.reset(tmp_path / "sandboxes")
    monkeypatch.setitem(
        verifier_sandbox.SUPPORTED_PROVIDERS,
        FAKE_PROVIDER,
        ProviderPolicy(
            task_init=True,
            compose_interpolation=False,
            multi_service_agent=True,
            container_hardening=True,
        ),
    )
    yield


@solver
def _write_answer(answer: str) -> Solver:
    """An agent that writes its answer where the task collects it."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        await sandbox().write_file("/app/answer.txt", answer)
        return state

    return solve


def _run(
    task_dir: Path,
    tmp_path: Path,
    answer: str = "42",
    agent: Solver | None = None,
    host_env_allow: str | None = None,
    **kwargs: Any,
) -> EvalLog:
    [log] = eval(
        harbor(
            path=task_dir, sandbox_env_name=FAKE_PROVIDER, host_env_allow=host_env_allow
        ),
        model="mockllm/model",
        solver=agent or _write_answer(answer),
        log_dir=str(tmp_path / "logs"),
        display="none",
        **kwargs,
    )
    return log


def _score(log: EvalLog) -> Any:
    assert log.status == "success", log.error
    assert log.samples and log.samples[0].scores
    return log.samples[0].scores["harbor_scorer"]


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(("answer", "reward"), [("42", 1.0), ("41", 0.0)])
def test_separate_task_is_graded_in_its_own_sandbox(
    tmp_path: Path, answer: str, reward: float
) -> None:
    """The grader runs in the verifier, on the artifacts moved from the agent."""
    log = _run(make_separate_task(tmp_path), tmp_path, answer)

    score = _score(log)
    assert score.value == reward
    assert score.metadata["evidence_incomplete"] is False
    assert score.metadata["verifier"]["mode"] == "separate"
    assert score.metadata["verifier"]["provider"] == FAKE_PROVIDER
    logs_artifacts, app = score.metadata["verifier"]["artifacts"]
    assert (logs_artifacts["source"], logs_artifacts["status"]) == (
        "/logs/artifacts",
        "empty",
    )
    assert (app["source"], app["status"], app["files"]) == ("/app", "ok", 1)
    assert len(app["sha256"]) == 64

    [agent], [verifier] = FakeProvider.agents(), FakeProvider.verifiers()
    # The agent's sandbox got the artifacts directory before the solver ran,
    # and never the tests or a reward.
    assert agent.path("/logs/artifacts").is_dir()
    assert not agent.path("/tests").exists()
    assert not agent.path("/logs/verifier").exists()
    assert verifier.path("/tests/test.sh").is_file()
    assert FakeProvider.cleaned.count(verifier) == 1

    assert log.samples
    spans = [e.name for e in log.samples[0].events if isinstance(e, SpanBeginEvent)]
    assert spans.index("verifier") < spans.index("artifact transfer")


@NEEDS_POSIX_HOST
@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_test_script_without_a_shebang_runs_under_bash(tmp_path: Path) -> None:
    """The separate verifier picks the interpreter as the shared one does."""
    script = PASS_IF_ANSWER_IS_42.replace("#!/bin/sh\n", "[[ -n $BASH_VERSION ]] && ")

    log = _run(make_separate_task(tmp_path, test_sh=script), tmp_path)

    assert _score(log).value == 1.0


@NEEDS_POSIX_HOST
def test_uploaded_test_script_runs_by_its_shebang(tmp_path: Path) -> None:
    """An uploaded script arrives without the execute bit and is given it.

    Left without, it would be handed to bash whatever its first line names.
    """
    script = (
        f"#!{sys.executable}\n"
        "import os\n"
        'reward = os.environ["SANDBOX_ROOT"] + "/logs/verifier/reward.txt"\n'
        'with open(reward, "w") as out:\n'
        '    out.write("1")\n'
    )

    log = _run(make_separate_task(tmp_path, test_sh=script), tmp_path)

    assert _score(log).value == 1.0


@NEEDS_POSIX_HOST
def test_test_script_runs_as_the_task_says_on_what_the_hooks_collected(
    tmp_path: Path,
) -> None:
    """Collect hooks run first; the script gets the task's user, workdir and time limit."""
    task_dir = make_separate_task(
        tmp_path,
        toml=(
            'user = "grader"\n'
            "timeout_sec = 77\n"
            "[[verifier.collect]]\n"
            'command = \'cp "$SANDBOX_ROOT/app/answer.txt" '
            '"$SANDBOX_ROOT/logs/artifacts/hook.txt"\'\n'
            '[environment]\nworkdir = "/app"\n'
        ),
        # Reads the answer by a relative name, and the hook's copy of it.
        test_sh=(
            "#!/bin/sh\n"
            'if [ "$(cat answer.txt)" = 42 ] && '
            '[ "$(cat "$SANDBOX_ROOT/logs/artifacts/hook.txt")" = 42 ]; then\n'
            '  echo 1 > "$SANDBOX_ROOT/logs/verifier/reward.txt"\n'
            "else\n"
            '  echo 0 > "$SANDBOX_ROOT/logs/verifier/reward.txt"\n'
            "fi\n"
        ),
    )

    assert _score(_run(task_dir, tmp_path)).value == 1.0

    [verifier] = FakeProvider.verifiers()
    graders = [
        (user, timeout)
        for (cmd, user), timeout in zip(
            verifier.calls, verifier.exec_timeouts, strict=True
        )
        if "/tests/test.sh ;;" in cmd[2]
    ]
    assert graders == [("grader", 77)]


@NEEDS_POSIX_HOST
def test_collect_hook_writes_artifacts_after_the_agent_removed_their_directory(
    tmp_path: Path,
) -> None:
    """``/logs/artifacts`` is there for the hooks whatever the agent did to it."""

    @solver
    def answer_and_remove_logs() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().write_file("/app/answer.txt", "42")
            await sandbox().exec(["rm", "-rf", "/logs/artifacts"])
            return state

        return solve

    task_dir = make_separate_task(
        tmp_path,
        toml=(
            "[[verifier.collect]]\n"
            'command = \'cp "$SANDBOX_ROOT/app/answer.txt" '
            '"$SANDBOX_ROOT/logs/artifacts/answer.txt"\'\n'
        ),
        test_sh=(
            "#!/bin/sh\n"
            'if [ "$(cat "$SANDBOX_ROOT/logs/artifacts/answer.txt")" = 42 ]; then\n'
            '  echo 1 > "$SANDBOX_ROOT/logs/verifier/reward.txt"\n'
            "else\n"
            '  echo 0 > "$SANDBOX_ROOT/logs/verifier/reward.txt"\n'
            "fi\n"
        ),
    )

    score = _score(_run(task_dir, tmp_path, agent=answer_and_remove_logs()))

    assert score.value == 1.0
    assert score.metadata["evidence_incomplete"] is False
    logs_artifacts = score.metadata["verifier"]["artifacts"][0]
    assert (logs_artifacts["source"], logs_artifacts["status"]) == (
        "/logs/artifacts",
        "ok",
    )


@NEEDS_POSIX_HOST
def test_link_left_at_the_artifacts_directory_is_not_opened_up(tmp_path: Path) -> None:
    """A link the agent put at ``/logs/artifacts`` is not followed at scoring."""

    @solver
    def answer_and_link_logs() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().write_file("/app/answer.txt", "42")
            await sandbox().exec(
                [
                    "sh",
                    "-c",
                    'mkdir -m 700 "$SANDBOX_ROOT/private" && rm -rf /logs/artifacts '
                    '&& ln -s "$SANDBOX_ROOT/private" /logs/artifacts',
                ]
            )
            return state

        return solve

    score = _score(
        _run(make_separate_task(tmp_path), tmp_path, agent=answer_and_link_logs())
    )

    [agent] = FakeProvider.agents()
    assert stat.S_IMODE(agent.path("/private").stat().st_mode) == 0o700
    assert score.metadata["evidence_incomplete"] is True
    logs_artifacts = score.metadata["verifier"]["artifacts"][0]
    assert (logs_artifacts["source"], logs_artifacts["reason"]) == (
        "/logs/artifacts",
        "the artifact's path is a symbolic link",
    )


@NEEDS_POSIX_HOST
def test_verifier_image_is_built_once_for_a_run_with_two_models(
    tmp_path: Path,
) -> None:
    """Two models in one eval run write two logs and share one verifier build."""
    logs = eval(
        harbor(path=make_separate_task(tmp_path), sandbox_env_name=FAKE_PROVIDER),
        model=["mockllm/model", "mockllm/other"],
        solver=_write_answer("42"),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    assert [_score(log).value for log in logs] == [1.0, 1.0]
    assert len({log.location for log in logs}) == 2
    assert len(FakeProvider.verifiers()) == 2
    verifier_builds = [
        name for name in FakeProvider.build_names if name.startswith("verifier-")
    ]
    assert len(verifier_builds) == 1


class _ImageWithAReward(FakeProvider):
    """A verifier whose image already holds a passing reward file."""

    def __init__(self, root: Path, ids: tuple[str, str] = ("1000", "1000")) -> None:
        super().__init__(root, ids)
        self.path("/logs/verifier").mkdir(parents=True)
        self.path("/logs/verifier/reward.json").write_text(
            '{"reward": 1}', encoding="utf-8"
        )


@NEEDS_POSIX_HOST
def test_reward_is_the_one_the_test_script_writes(tmp_path: Path) -> None:
    """A reward file the verifier's image holds is gone before the script runs."""
    FakeProvider.verifier_class = _ImageWithAReward

    score = _score(_run(make_separate_task(tmp_path), tmp_path, answer="41"))

    assert score.value == 0.0
    [verifier] = FakeProvider.verifiers()
    assert not verifier.path("/logs/verifier/reward.json").exists()


@NEEDS_POSIX_HOST
def test_max_artifact_bytes_caps_what_is_moved(tmp_path: Path) -> None:
    """The task's ``max_artifact_bytes`` is the limit the transfer applies."""

    @solver
    def answer_and_bulk() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().write_file("/app/answer.txt", "42")
            await sandbox().write_file("/app/bulk.bin", b"x" * 60_000)
            return state

        return solve

    [log] = eval(
        harbor(
            path=make_separate_task(tmp_path),
            sandbox_env_name=FAKE_PROVIDER,
            max_artifact_bytes=40_000,
        ),
        model="mockllm/model",
        solver=answer_and_bulk(),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    score = _score(log)
    assert score.value == 0.0
    assert score.metadata["evidence_incomplete"] is True
    logs_artifacts, app = score.metadata["verifier"]["artifacts"]
    assert logs_artifacts["status"] == "empty"
    assert (app["status"], app["reason"]) == (
        "too_large",
        "archive is over 40000 bytes",
    )


@NEEDS_POSIX_HOST
def test_max_artifact_members_caps_what_is_moved(tmp_path: Path) -> None:
    """The task's ``max_artifact_members`` is the limit the transfer applies."""

    @solver
    def answer_and_many_files() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().write_file("/app/answer.txt", "42")
            for n in range(5):
                await sandbox().write_file(f"/app/part{n}.txt", "x")
            return state

        return solve

    [log] = eval(
        harbor(
            path=make_separate_task(tmp_path),
            sandbox_env_name=FAKE_PROVIDER,
            max_artifact_members=4,
        ),
        model="mockllm/model",
        solver=answer_and_many_files(),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    score = _score(log)
    assert score.value == 0.0
    _, app = score.metadata["verifier"]["artifacts"]
    assert (app["status"], app["reason"]) == (
        "too_large",
        "archive has more than 4 members",
    )


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("keep", [True, False])
def test_verifier_sandbox_is_kept_only_when_asked(tmp_path: Path, keep: bool) -> None:
    """``keep_verifier_sandbox`` decides whether the scorer removes the verifier."""
    [log] = eval(
        harbor(
            path=make_separate_task(tmp_path),
            sandbox_env_name=FAKE_PROVIDER,
            keep_verifier_sandbox=keep,
        ),
        model="mockllm/model",
        solver=_write_answer("42"),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    assert _score(log).value == 1.0
    [verifier] = FakeProvider.verifiers()
    assert FakeProvider.cleaned.count(verifier) == (0 if keep else 1)


@NEEDS_POSIX_HOST
def test_missing_artifact_is_graded_and_marked_incomplete(tmp_path: Path) -> None:
    """A declared artifact that never arrives is flagged, not an error."""
    task_dir = make_separate_task(tmp_path)
    toml = (task_dir / "task.toml").read_text(encoding="utf-8")
    (task_dir / "task.toml").write_text(
        toml.replace('["/app"]', '["/app", "/app/answer.txt", "/results"]'),
        encoding="utf-8",
    )

    score = _score(_run(task_dir, tmp_path))

    assert score.value == 1.0
    assert score.metadata["evidence_incomplete"] is True
    first_line = score.explanation.splitlines()[0]
    assert first_line.startswith("Evidence incomplete: 1 of 4 artifact entries")
    assert "/results (missing" in first_line
    # The entry inside /app is skipped but arrives with it: not incomplete.
    assert "/app/answer.txt" not in first_line
    statuses = {
        a["source"]: a["status"] for a in score.metadata["verifier"]["artifacts"]
    }
    assert statuses["/app/answer.txt"] == "skipped"


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("file_users", [True, False])
def test_nothing_before_the_test_script_depends_on_the_working_directory(
    tmp_path: Path, file_users: bool
) -> None:
    """Putting an artifact in place may remove the image's working directory.

    Every command in the verifier is run from ``/``, but for the one that
    asks where the image starts, before anything is changed, and the test
    script itself.
    """
    FakeProvider.file_users = file_users

    assert _score(_run(make_separate_task(tmp_path), tmp_path)).value == 1.0

    [verifier] = FakeProvider.verifiers()
    elsewhere = [
        cmd
        for (cmd, _), cwd in zip(verifier.calls, verifier.exec_cwds, strict=True)
        if cwd != "/"
    ]
    assert elsewhere[0] == ["sh", "-c", "pwd"]
    assert len(elsewhere) == 2 and "test.sh" in " ".join(elsewhere[1])


@NEEDS_POSIX_HOST
def test_artifacts_are_collected_after_the_agent_removed_its_working_directory(
    tmp_path: Path,
) -> None:
    """Nothing run in the agent's sandbox at scoring starts in that directory."""

    @solver
    def answer_and_remove_the_working_directory() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().write_file("/app/answer.txt", "42")
            await sandbox().exec(["rm", "-rf", "/logs/artifacts"], cwd="/")
            sandbox().as_type(FakeProvider).start_dir = "/work"
            return state

        return solve

    score = _score(
        _run(
            make_separate_task(tmp_path),
            tmp_path,
            agent=answer_and_remove_the_working_directory(),
        )
    )

    assert score.value == 1.0
    assert score.metadata["evidence_incomplete"] is False
    # The artifacts directory was made again, and both entries were read.
    assert [
        (a["source"], a["status"]) for a in score.metadata["verifier"]["artifacts"]
    ] == [("/logs/artifacts", "empty"), ("/app", "ok")]


def test_only_named_commands_are_started_without_the_root_directory() -> None:
    """A command run with the sandbox's own ``exec`` may depend on a directory.

    Every other one goes through ``exec_in_root_dir``. The ones listed here
    are the helper itself, the commands that need a directory of their own
    (the test script, the collect hooks, the question of where the image
    starts), and the ones outside separate-mode scoring. A new direct call
    is added here only when it is one of those.
    """
    package = Path(inspect_harbor.__file__).parent / "_harbor"
    direct: dict[tuple[str, str], int] = {}
    for module in sorted(package.glob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, ast.AsyncFunctionDef):
                continue
            calls = sum(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "exec"
                for child in function.body
                for node in _own_nodes(child)
            )
            if calls:
                direct[(module.name, function.name)] = calls

    assert direct == {
        ("sandbox_utils.py", "exec_in_root_dir"): 1,
        # Need a directory of their own.
        ("scorer.py", "_working_directory"): 1,
        ("scorer.py", "_run_test_script"): 1,
        ("scorer.py", "_run_verifier_collect"): 1,
        # Not part of separate-mode scoring.
        ("scorer.py", "_run_verifier"): 4,
        ("sandbox_utils.py", "cleanup_sandbox_directories"): 1,
        ("sandbox_utils.py", "_switch_trial"): 1,
        ("sandbox_utils.py", "_id_answers"): 1,
        ("solver.py", "solve"): 1,
        # Runs in every task, before the agent.
        ("setup.py", "_create_agent_logs_dir"): 1,
    }


def _own_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """``node`` and what is below it, but for functions defined inside it."""
    yield node
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from _own_nodes(child)


@NEEDS_POSIX_HOST
def test_test_script_is_started_in_the_image_working_directory_by_name(
    tmp_path: Path,
) -> None:
    """The directory may have been removed and made again since the start."""
    FakeProvider.workdir = "/app/project"

    assert _score(_run(make_separate_task(tmp_path), tmp_path)).value == 1.0

    [verifier] = FakeProvider.verifiers()
    [started_in] = [
        cwd
        for (cmd, _), cwd in zip(verifier.calls, verifier.exec_cwds, strict=True)
        if cwd != "/" and cmd != ["sh", "-c", "pwd"]
    ]
    assert started_in == "/app/project"
    assert verifier.path("/app/project").is_dir()


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("answer", ["/app/project\r\n", "/app/project\nmore\n"])
def test_working_directory_that_is_not_one_line_is_not_used(
    tmp_path: Path, answer: str
) -> None:
    """The test script then starts where the provider puts it."""
    verifier_class = FakeProvider.verifier_class or FakeProvider
    run = verifier_class.exec

    async def exec(
        self: FakeProvider, cmd: list[str], *args: Any, **kwargs: Any
    ) -> Any:
        if cmd == ["sh", "-c", "pwd"]:
            return ExecResult(True, 0, answer, "")
        return await run(self, cmd, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(verifier_class, "exec", exec)
        assert _score(_run(make_separate_task(tmp_path), tmp_path)).value == 1.0

    [verifier] = FakeProvider.verifiers()
    cwds = [
        cwd
        for (cmd, _), cwd in zip(verifier.calls, verifier.exec_cwds, strict=True)
        if cmd != ["sh", "-c", "pwd"]
    ]
    assert set(cwds) == {"/", None}


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    "workdir",
    [
        "/app/out",
        "//app/out",
        "/app/out/..",
        "/app/out/",
        "//app/./out",
    ],
)
def test_file_left_at_the_working_directory_is_graded_and_marked(
    tmp_path: Path, workdir: str
) -> None:
    """The agent decides what is at an artifact's path, here not a directory.

    Repeated slashes, ``.`` parts and a trailing slash do not change which
    path the working directory is.
    """

    @solver
    def leave_a_file() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().exec(
                [
                    "sh",
                    "-c",
                    'mkdir -p "$SANDBOX_ROOT/app" && echo 42 > "$SANDBOX_ROOT/app/out"',
                ]
            )
            return state

        return solve

    FakeProvider.workdir = workdir
    task_dir = make_separate_task(tmp_path)
    toml = (task_dir / "task.toml").read_text(encoding="utf-8")
    (task_dir / "task.toml").write_text(
        toml.replace('["/app"]', '["/app/out"]'), encoding="utf-8"
    )

    score = _score(_run(task_dir, tmp_path, agent=leave_a_file()))

    assert score.value == 0.0
    assert score.metadata["evidence_incomplete"] is True
    assert score.explanation.splitlines()[0] == (
        "Evidence incomplete: the artifacts left no directory at the verifier's "
        f"working directory {workdir}; the test script was started in /"
    )
    [verifier] = [box for name, _, box in FakeProvider.started if "verifier" in name]
    assert verifier.path("/app/out").is_file()


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("workdir", ["/app/work/../out", "//app/out/.."])
def test_working_directory_with_dot_dot_is_not_read_as_an_artifact_path(
    tmp_path: Path, workdir: str
) -> None:
    """Where ``..`` leads depends on links in the image, so it is not guessed."""

    @solver
    def leave_a_file() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().exec(
                [
                    "sh",
                    "-c",
                    'mkdir -p "$SANDBOX_ROOT/app" && echo 42 > "$SANDBOX_ROOT/app/out"',
                ]
            )
            return state

        return solve

    FakeProvider.workdir = workdir
    task_dir = make_separate_task(tmp_path)
    toml = (task_dir / "task.toml").read_text(encoding="utf-8")
    (task_dir / "task.toml").write_text(
        toml.replace('["/app"]', '["/app/out"]'), encoding="utf-8"
    )

    log = _run(task_dir, tmp_path, agent=leave_a_file())

    assert log.status == "error" and log.error is not None
    assert "Could not make the directory" in log.error.message


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("left", ["file", "nothing"])
def test_configured_working_directory_is_looked_at_after_the_transfer(
    tmp_path: Path, left: str
) -> None:
    """The image need not have the directory an artifact is to bring.

    What is at the path once the artifacts are in place decides: a file
    there is graded from ``/`` and marked, and with nothing there the
    directory is made.
    """

    @solver
    def answer() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().exec(
                [
                    "sh",
                    "-c",
                    'mkdir -p "$1" && echo 42 > "$1/answer.txt" && '
                    'if [ "$2" = file ]; then echo x > "$1/work"; fi',
                    "sh",
                    "/app",
                    left,
                ]
            )
            return state

        return solve

    task_dir = make_separate_task(
        tmp_path, toml='[environment]\nworkdir = "/app/work"\n'
    )

    score = _score(_run(task_dir, tmp_path, agent=answer()))

    assert score.value == 1.0
    [verifier] = FakeProvider.verifiers()
    if left == "file":
        assert score.metadata["evidence_incomplete"] is True
        assert score.explanation.splitlines()[0] == (
            "Evidence incomplete: the artifacts left no directory at the "
            "verifier's working directory /app/work; the test script was "
            "started in /"
        )
        assert "/app/work" not in verifier.exec_cwds
    else:
        assert score.metadata["evidence_incomplete"] is False
        assert "/app/work" in verifier.exec_cwds
        assert verifier.path("/app/work").is_dir()


@NEEDS_POSIX_HOST
def test_image_working_directory_is_kept_when_another_one_is_configured(
    tmp_path: Path,
) -> None:
    """A provider writes files from the image's directory, whatever the task names."""
    FakeProvider.workdir = "/app/project"
    task_dir = make_separate_task(tmp_path, toml='[environment]\nworkdir = "/app"\n')

    assert _score(_run(task_dir, tmp_path)).value == 1.0

    [verifier] = FakeProvider.verifiers()
    assert verifier.path("/app/project").is_dir()


@NEEDS_POSIX_HOST
def test_artifact_that_lost_members_is_marked_incomplete(tmp_path: Path) -> None:
    """A tree the verifier sees with holes is graded, and flagged as such."""

    @solver
    def answer_and_links() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().exec(
                [
                    "sh",
                    "-c",
                    'mkdir -p "$1" && cd "$1" && echo 42 > answer.txt && '
                    "ln -s /etc/passwd absolute && ln -s ../up parent",
                    "sh",
                    "/app",
                ]
            )
            return state

        return solve

    score = _score(
        _run(make_separate_task(tmp_path), tmp_path, agent=answer_and_links())
    )

    assert score.value == 1.0
    assert score.metadata["evidence_incomplete"] is True
    first_line = score.explanation.splitlines()[0]
    assert first_line.startswith(
        "Evidence incomplete: 1 of 2 artifact entries reached the verifier with "
        "members left out: /app ("
    )
    assert "2 link pointing outside the artifact" in first_line
    [app] = [
        a for a in score.metadata["verifier"]["artifacts"] if a["source"] == "/app"
    ]
    assert (app["status"], app["skipped_members"]) == ("ok", 2)
    assert app["skipped_reasons"] == {"link pointing outside the artifact": 2}


# A verifier sandbox that looks, to the scorer, like a single Daytona sandbox:
# exec input is staged as a file there, so host values go in the exec
# environment instead.
_DaytonaLikeVerifier = type(
    "DaytonaSingleServiceEnvironment",
    (FakeProvider,),
    {
        "__module__": "inspect_sandboxes.daytona._single_env",
        "__registry_info__": RegistryInfo(type="sandboxenv", name="daytona"),
    },
)


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("verifier_class", "route"),
    [
        pytest.param(None, "stdin", id="stdin"),
        pytest.param(_DaytonaLikeVerifier, "env", id="exec-environment"),
    ],
)
def test_host_values_reach_the_test_script_and_nothing_else(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verifier_class: type[FakeProvider] | None,
    route: str,
) -> None:
    """Keys go by the route for the verifier's provider and are scrubbed from logs."""
    monkeypatch.setenv("HOST_JUDGE_KEY", JUDGE_KEY)
    monkeypatch.setenv("HOST_ENV_KEY", ENV_KEY)
    FakeProvider.verifier_class = verifier_class
    task_dir = make_separate_task(
        tmp_path,
        toml=(
            '[verifier.env]\nJUDGE_KEY = "${HOST_JUDGE_KEY}"\n'
            "[verifier.environment.env]\n"
            'ENV_KEY = "${HOST_ENV_KEY}"\nMODE = "grading"\n'
        ),
        test_sh=KEYS_TEST_SH,
    )

    log = _run(task_dir, tmp_path, host_env_allow="HOST_JUDGE_KEY,HOST_ENV_KEY")

    score = _score(log)
    assert score.value == 1.0
    assert "judge=[redacted: JUDGE_KEY] env=[redacted: ENV_KEY] mode=grading" in (
        score.explanation
    )
    assert score.metadata["reward_dict"] == {"reward": 1, "[redacted: JUDGE_KEY]": 2}
    # Nothing the log holds, decoded, has either value.
    decoded = json.dumps(json.loads(log.model_dump_json()))
    assert JUDGE_KEY not in decoded and ENV_KEY not in decoded
    # The route is the one for the sandbox the verifier runs in.
    [verifier] = FakeProvider.verifiers()
    [(_, stdin, exec_env)] = [
        io for io in verifier.exec_io if len(io[0]) == 3 and "if [ -x" in io[0][2]
    ]
    if route == "stdin":
        assert isinstance(stdin, str) and JUDGE_KEY in stdin and ENV_KEY in stdin
        assert JUDGE_KEY not in exec_env.values()
    else:
        assert stdin is None
        assert (exec_env["JUDGE_KEY"], exec_env["ENV_KEY"]) == (JUDGE_KEY, ENV_KEY)
    # The verifier's container was configured with the task's own value only.
    [(_, config, _)] = [s for s in FakeProvider.started if s[0].startswith("verifier-")]
    assert config.services["default"].environment == ["MODE=grading"]
    # The reward was read without a sandbox event; one record stands for it.
    assert log.samples
    events = log.samples[0].events
    assert not [
        e for e in events if isinstance(e, SandboxEvent) and "reward" in (e.file or "")
    ]
    assert [
        e.data["file"]
        for e in events
        if isinstance(e, InfoEvent)
        and isinstance(e.data, dict)
        and e.data.get("action") == "read_reward"
    ] == ["/logs/verifier/reward.json"]


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("ids", "file_users", "written"),
    [
        pytest.param(("1000", "1000"), True, ("/tests/test.sh", "root"), id="as-root"),
        pytest.param(("0", "0"), True, ("/tests/test.sh", None), id="root-image"),
        # The file API takes no user: staged as the default user, placed by root.
        pytest.param(("1000", "1000"), False, None, id="no-file-user"),
    ],
)
def test_tests_and_artifacts_arrive_whoever_the_default_user_is(
    tmp_path: Path,
    ids: tuple[str, str],
    file_users: bool,
    written: tuple[str, str | None] | None,
) -> None:
    """An image whose default user is not root still receives its files."""
    FakeProvider.default_ids = ids
    FakeProvider.file_users = file_users

    assert _score(_run(make_separate_task(tmp_path), tmp_path)).value == 1.0

    [verifier] = FakeProvider.verifiers()
    if written is not None:
        assert written in verifier.writes
        return
    assert verifier.writes
    assert all(
        file.startswith("/tmp/.inspect-harbor-staged-") and user is None
        for file, user in verifier.writes
    )
    placed = [
        cmd
        for cmd, user in verifier.calls
        if user == "root" and len(cmd) > 2 and "cat --" in cmd[2]
    ]
    assert "/tests/test.sh" in [cmd[-1] for cmd in placed]
    assert list(verifier.path("/tmp").glob(".inspect-harbor-staged-*")) == []


@NEEDS_POSIX_HOST
def test_verifier_follows_the_provider_the_sample_runs_on(tmp_path: Path) -> None:
    """A sandbox chosen after load decides; an unsupported one fails before the agent."""
    log = _run(
        make_separate_task(tmp_path), tmp_path, sandbox="harbor_fake_unsupported"
    )

    assert log.status == "error"
    assert log.error is not None
    assert "not supported yet on the 'harbor_fake_unsupported'" in log.error.message
    assert FakeProvider.verifiers() == []
    # The agent never ran: nothing was spent on a sample that cannot be graded.
    [agent] = FakeProvider.agents()
    assert not agent.path("/app/answer.txt").exists()


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("toml", "seen"),
    [
        pytest.param("", "/tests", id="default"),
        pytest.param(
            '[verifier.environment.env]\nTEST_DIR = "/opt/grader"\n',
            "/opt/grader",
            id="set-on-the-container",
        ),
        pytest.param(
            '[verifier.env]\nTEST_DIR = "/srv/checks"\n'
            '[verifier.environment.env]\nTEST_DIR = "/opt/grader"\n',
            "/srv/checks",
            id="set-for-the-script-too",
        ),
    ],
)
@pytest.mark.parametrize("switches_user", [False, True])
def test_test_dir_default_gives_way_to_the_task(
    tmp_path: Path, toml: str, seen: str, switches_user: bool
) -> None:
    """``TEST_DIR`` is ``/tests`` only when the task does not set it.

    The container's values also reach a test script run as ``[verifier].user``
    on a provider whose user switch drops the container's environment.
    """
    if switches_user:
        FakeProvider.user_keeps_env = False
        toml = 'user = "nobody"\n' + toml
    task_dir = make_separate_task(
        tmp_path,
        toml=toml,
        test_sh=(
            '#!/bin/sh\necho "TEST_DIR=$TEST_DIR"\n'
            'echo 1 > "$SANDBOX_ROOT/logs/verifier/reward.txt"\n'
        ),
    )

    score = _score(_run(task_dir, tmp_path))

    assert score.value == 1.0
    assert f"TEST_DIR={seen}\n" in score.explanation


@sandboxenv(name="harbor_fake_unhardened")
class _UnhardenedProvider(FakeProvider):
    """A provider that does not apply a verifier's container hardening.

    Its verifier sandboxes hold the test script, as a built image would.
    """

    @classmethod
    @override
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        environments = await super().sample_init(task_name, config, metadata)
        if task_name.startswith("verifier-"):
            for env in environments.values():
                assert isinstance(env, FakeProvider)
                script = env.path("/tests/test.sh")
                script.parent.mkdir(parents=True, exist_ok=True)
                script.write_text(PASS_IF_ANSWER_IS_42, encoding="utf-8")
        return environments


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("loaded_for", "warned_at_scoring"),
    [
        pytest.param(FAKE_PROVIDER, True, id="sandbox-chosen-after-load"),
        pytest.param("harbor_fake_unhardened", False, id="already-warned-at-load"),
        pytest.param(
            "harbor_fake_unhardened then " + FAKE_PROVIDER,
            True,
            id="loaded-again-for-another-provider",
        ),
    ],
)
def test_unapplied_hardening_is_reported_for_the_provider_the_verifier_runs_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    loaded_for: str,
    warned_at_scoring: bool,
) -> None:
    """A sandbox chosen after load does not hide that hardening was dropped."""
    monkeypatch.setitem(
        verifier_sandbox.SUPPORTED_PROVIDERS,
        "harbor_fake_unhardened",
        ProviderPolicy(
            task_init=True,
            compose_interpolation=False,
            multi_service_agent=True,
            container_hardening=False,
        ),
    )
    monkeypatch.setattr(verifier_sandbox, "_hardening_warned", {})
    task_dir = make_separate_task(tmp_path, toml="[verifier.environment]\n")
    (task_dir / "tests" / "Dockerfile").write_text(
        "FROM python:3.12\n", encoding="utf-8"
    )
    (task_dir / "tests" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    pids_limit: 64\n    cap_drop: [ALL]\n",
        encoding="utf-8",
    )
    message = (
        "The 'harbor_fake_unhardened' sandbox provider does not apply these "
        "container settings of a separate verifier; it runs without them:\n"
        "  - separate-task (pids_limit, cap_drop)"
    )

    with caplog.at_level(logging.WARNING):
        *earlier, last = loaded_for.split(" then ")
        for name in earlier:
            harbor(path=task_dir, sandbox_env_name=name)
        caplog.clear()
        task = harbor(path=task_dir, sandbox_env_name=last)
        at_load = caplog.text.count(message)
        [log] = eval(
            task,
            model="mockllm/model",
            solver=_write_answer("42"),
            sandbox="harbor_fake_unhardened",
            epochs=2,
            log_dir=str(tmp_path / "logs"),
            display="none",
        )

    assert log.status == "success", log.error
    assert at_load == (0 if warned_at_scoring else 1)
    # Once for the task, whichever step said it, and not once per epoch.
    assert caplog.text.count(message) == 1


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("ids", "cap_drop", "refused"),
    [
        pytest.param(("1000", "1000"), "[ALL]", True, id="image-user-not-root"),
        pytest.param(("0", "0"), "[ALL]", False, id="image-user-root"),
        pytest.param(("1000", "1000"), "[NET_RAW]", False, id="chown-kept"),
    ],
)
def test_dropped_chown_is_refused_for_an_image_whose_own_user_is_not_root(
    tmp_path: Path, ids: tuple[str, str], cap_drop: str, refused: bool
) -> None:
    """Who the image's user is shows only once the verifier runs; said then."""
    FakeProvider.default_ids = ids
    task_dir = make_separate_task(tmp_path, toml="[verifier.environment]\n")
    (task_dir / "tests" / "Dockerfile").write_text(
        "FROM python:3.12\n", encoding="utf-8"
    )
    (task_dir / "tests" / "docker-compose.yaml").write_text(
        f"services:\n  main:\n    cap_drop: {cap_drop}\n", encoding="utf-8"
    )

    log = _run(task_dir, tmp_path)

    assert log.status == "error" and log.error is not None
    [agent] = FakeProvider.agents()
    packed = any("tar -cf" in " ".join(cmd) for cmd, _ in agent.calls)
    if not refused:
        # Got as far as looking for the tests, which the fake image lacks.
        assert "no test script" in log.error.message
        assert packed
        return
    assert "drops the CHOWN" in log.error.message
    assert "default user of the verifier's image is not root" in log.error.message
    # Nothing was moved before it was said.
    assert not packed


@NEEDS_POSIX_HOST
def test_scoring_from_outside_the_sample_starts_no_verifier(tmp_path: Path) -> None:
    """Scoring a running sample from outside it is refused; its own scoring works."""
    raised: list[str] = []
    started: list[int] = []

    @solver
    def scored_from_outside() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            await sandbox().write_file("/app/answer.txt", "42")
            environments = sandbox_environments_context_var.get()
            default = sandbox_default_context_var.get()
            log = transcript()

            async def score() -> None:
                # What Inspect binds for scoring it starts from outside the
                # sample: the transcript and the sandboxes, not the sample.
                init_transcript(log)
                sandbox_environments_context_var.set(environments)
                sandbox_default_context_var.set(default)
                sandbox_with_environments_context_var.set({})
                await harbor_scorer()(state, Target(""))

            try:
                await asyncio.get_running_loop().create_task(
                    score(), context=contextvars.Context()
                )
            except Exception as exc:
                raised.append(f"{type(exc).__name__}: {exc}")
            started.append(len(FakeProvider.verifiers()))
            return state

        return solve

    score = _score(
        _run(make_separate_task(tmp_path), tmp_path, agent=scored_from_outside())
    )

    assert len(raised) == 1 and raised[0].startswith("VerifierStartupError")
    assert "inspect ctl sample score" in raised[0]
    assert started == [0]
    assert score.value == 1.0
    assert len(FakeProvider.verifiers()) == 1


@NEEDS_POSIX_HOST
def test_scorer_repeats_the_chown_refusal_for_a_sandbox_chosen_after_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task loaded where ``cap_drop`` is not applied is not run where it is."""
    monkeypatch.setitem(
        verifier_sandbox.SUPPORTED_PROVIDERS,
        "harbor_fake_unhardened",
        ProviderPolicy(
            task_init=True,
            compose_interpolation=False,
            multi_service_agent=True,
            container_hardening=False,
        ),
    )
    task_dir = make_separate_task(
        tmp_path, toml='user = "nobody"\n[verifier.environment]\n'
    )
    (task_dir / "tests" / "Dockerfile").write_text(
        "FROM python:3.12\n", encoding="utf-8"
    )
    (task_dir / "tests" / "docker-compose.yaml").write_text(
        "services:\n  main:\n    cap_drop: [ALL]\n", encoding="utf-8"
    )
    task = harbor(path=task_dir, sandbox_env_name="harbor_fake_unhardened")

    [log] = eval(
        task,
        model="mockllm/model",
        solver=_write_answer("42"),
        sandbox=FAKE_PROVIDER,
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    assert log.status == "error"
    assert log.error is not None and "drops the CHOWN" in log.error.message
    assert FakeProvider.verifiers() == []


_HOST_VALUES_TOML = (
    '[verifier.env]\nJUDGE_KEY = "${HOST_JUDGE_KEY%s}"\n'
    "[verifier.environment.env]\n"
    'ENV_KEY = "${HOST_ENV_KEY%s}"\nMODE = "grading"\n'
)


def test_separate_verifier_reads_no_host_variable_that_was_not_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both of the verifier's ``env`` tables are held to ``host_env_allow`` at load."""
    monkeypatch.setenv("HOST_JUDGE_KEY", JUDGE_KEY)
    monkeypatch.setenv("HOST_ENV_KEY", ENV_KEY)
    task_dir = make_separate_task(tmp_path, toml=_HOST_VALUES_TOML % ("", ""))

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor(path=task_dir, sandbox_env_name=FAKE_PROVIDER)

    assert refused.value.needed == {
        "`[verifier].env`": ["HOST_JUDGE_KEY"],
        "`[verifier.environment].env`": ["HOST_ENV_KEY"],
    }
    assert JUDGE_KEY not in str(refused.value) and ENV_KEY not in str(refused.value)


@NEEDS_POSIX_HOST
def test_separate_verifier_gets_the_default_of_a_variable_that_was_not_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A ``:-default`` stands in for a host value, and loading names the variables."""
    monkeypatch.setenv("HOST_JUDGE_KEY", JUDGE_KEY)
    monkeypatch.setenv("HOST_ENV_KEY", ENV_KEY)
    task_dir = make_separate_task(
        tmp_path,
        toml=_HOST_VALUES_TOML % (":-no-judge", ":-no-env"),
        test_sh=(
            "#!/bin/sh\n"
            'echo "judge=$JUDGE_KEY env=$ENV_KEY"\n'
            'echo 1 > "$SANDBOX_ROOT/logs/verifier/reward.txt"\n'
        ),
    )

    with caplog.at_level(logging.WARNING, logger="inspect_harbor._harbor.task"):
        log = _run(task_dir, tmp_path)

    assert "judge=no-judge env=no-env" in _score(log).explanation
    assert "not named in host_env_allow: HOST_ENV_KEY, HOST_JUDGE_KEY" in caplog.text
    dumped = log.model_dump_json()
    assert JUDGE_KEY not in dumped and ENV_KEY not in dumped


@NEEDS_POSIX_HOST
def test_scorer_holds_a_sample_not_loaded_here_to_its_own_allowed_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The names stored with the sample decide, and no verifier is started."""
    monkeypatch.setenv("HOST_JUDGE_KEY", JUDGE_KEY)
    monkeypatch.setenv("HOST_ENV_KEY", ENV_KEY)
    task_dir = make_separate_task(tmp_path, toml=_HOST_VALUES_TOML % ("", ""))
    task = harbor(
        path=task_dir,
        sandbox_env_name=FAKE_PROVIDER,
        host_env_allow="HOST_JUDGE_KEY,HOST_ENV_KEY",
    )
    for sample in task.dataset:
        assert sample.metadata is not None
        sample.metadata[HOST_ENV_ALLOW_METADATA_KEY] = ["HOST_JUDGE_KEY"]

    [log] = eval(
        task,
        model="mockllm/model",
        solver=_write_answer("42"),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    assert log.status == "error" and log.error is not None
    assert "HOST_ENV_KEY" in log.error.message
    dumped = log.model_dump_json()
    assert JUDGE_KEY not in dumped and ENV_KEY not in dumped
    assert FakeProvider.verifiers() == []


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("stored_names", "table", "opt_in_at_scoring"),
    [
        (None, "verifier.env", None),
        ([], "verifier.env", None),
        (["ANOTHER_VARIABLE"], "verifier.env", None),
        ([], "verifier.environment.env", None),
        ([], "verifier.env", "true"),
    ],
)
def test_scorer_repeats_the_allowlist_refusal_for_a_sample_not_loaded_here(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored_names: list[str] | None,
    table: str,
    opt_in_at_scoring: str | None,
) -> None:
    """A task built while the opt-in was set is not graded once it is unset.

    Nor is one whose stored list of host variables was changed since, in either
    table, nor one scored with the opt-in set to something other than ``1``.
    """
    monkeypatch.setenv("HOST_JUDGE_KEY", JUDGE_KEY)
    monkeypatch.setenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR, "1")
    task_dir = make_separate_task(
        tmp_path,
        toml=(
            '[verifier.environment]\nnetwork_mode = "allowlist"\n'
            'allowed_hosts = ["api.example.com"]\n'
            f'[{table}]\nJUDGE_KEY = "${{HOST_JUDGE_KEY}}"\n'
        ),
    )
    task = harbor(
        path=task_dir, sandbox_env_name=FAKE_PROVIDER, host_env_allow="HOST_JUDGE_KEY"
    )
    if opt_in_at_scoring is None:
        monkeypatch.delenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR)
    else:
        monkeypatch.setenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR, opt_in_at_scoring)
    if stored_names is not None:
        for sample in task.dataset:
            assert sample.metadata is not None
            plan = sample.metadata[VERIFIER_PLAN_METADATA_KEY]
            plan["unenforced_allowlist_host_vars"] = stored_names

    [log] = eval(
        task,
        model="mockllm/model",
        solver=_write_answer("42"),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    assert log.status == "error" and log.error is not None
    assert ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR in log.error.message
    assert ("HOST_JUDGE_KEY" if stored_names is None else "JUDGE_KEY") in (
        log.error.message
    )
    assert JUDGE_KEY not in log.model_dump_json()
    assert FakeProvider.verifiers() == []


@NEEDS_POSIX_HOST
def test_scorer_grades_an_unenforced_allowlist_with_the_opt_in_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the opt-in the host value is read and the verifier is started.

    The stored list of names is emptied, so that only the refusal on the
    values that were read is asked.
    """
    monkeypatch.setenv("HOST_JUDGE_KEY", JUDGE_KEY)
    monkeypatch.setenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR, "1")
    task_dir = make_separate_task(
        tmp_path,
        toml=(
            '[verifier.environment]\nnetwork_mode = "allowlist"\n'
            'allowed_hosts = ["api.example.com"]\n'
            '[verifier.env]\nJUDGE_KEY = "${HOST_JUDGE_KEY}"\n'
        ),
    )
    task = harbor(
        path=task_dir, sandbox_env_name=FAKE_PROVIDER, host_env_allow="HOST_JUDGE_KEY"
    )
    for sample in task.dataset:
        assert sample.metadata is not None
        sample.metadata[VERIFIER_PLAN_METADATA_KEY][
            "unenforced_allowlist_host_vars"
        ] = []

    [log] = eval(
        task,
        model="mockllm/model",
        solver=_write_answer("42"),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    assert log.status == "success"
    assert len(FakeProvider.verifiers()) == 1


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("table", ["verifier.env", "verifier.environment.env"])
def test_unenforced_allowlist_is_graded_when_its_host_variable_was_not_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    """A variable ``host_env_allow`` does not name is not read, so none can leave."""
    monkeypatch.delenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR, raising=False)
    monkeypatch.setenv("JUDGE_MODEL", "host-model-0123456789")
    task_dir = make_separate_task(
        tmp_path,
        toml=(
            '[verifier.environment]\nnetwork_mode = "allowlist"\n'
            'allowed_hosts = ["api.example.com"]\n'
            f'[{table}]\nJUDGE_MODEL = "${{JUDGE_MODEL:-gpt-4}}"\n'
        ),
        test_sh=(
            "#!/bin/sh\n"
            'echo "model=$JUDGE_MODEL"\n'
            'echo 1 > "$SANDBOX_ROOT/logs/verifier/reward.txt"\n'
        ),
    )

    log = _run(task_dir, tmp_path)

    assert "model=gpt-4\n" in _score(log).explanation
    assert "host-model-0123456789" not in log.model_dump_json()


@NEEDS_POSIX_HOST
def test_scorer_repeats_a_plan_refusal_for_a_sample_not_loaded_here(
    tmp_path: Path,
) -> None:
    """A refusal stored with the plan stops scoring when loading did not see it."""
    task = harbor(path=make_separate_task(tmp_path), sandbox_env_name=FAKE_PROVIDER)
    for sample in task.dataset:
        assert sample.metadata is not None
        sample.metadata[VERIFIER_PLAN_METADATA_KEY]["refusals"] = [
            REFUSAL_RELATIVE_ARTIFACT
        ]

    [log] = eval(
        task,
        model="mockllm/model",
        solver=_write_answer("42"),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    assert log.status == "error" and log.error is not None
    assert f"is not supported: {REFUSAL_RELATIVE_ARTIFACT}" in log.error.message
    assert FakeProvider.verifiers() == []


@pytest.mark.parametrize(
    ("plan", "verifier", "message"),
    [
        pytest.param(
            None,
            {"environment_mode": "separate"},
            "has no verifier plan",
            id="missing-plan",
        ),
        pytest.param(
            None,
            {"environment_mode": "separate", "timeout_sec": "abc"},
            "has no verifier plan",
            id="missing-plan-invalid-config-separate-mode",
        ),
        pytest.param(
            None,
            {"environment": {"docker_image": "grader"}, "timeout_sec": "abc"},
            "has no verifier plan",
            id="missing-plan-invalid-config-verifier-environment",
        ),
        pytest.param(
            {"version": 99},
            {"environment_mode": "separate"},
            "has version 99",
            id="unknown-version",
        ),
        pytest.param(
            {"version": 1},
            {"environment_mode": "separate"},
            "cannot be read",
            id="unreadable-plan",
        ),
    ],
)
async def test_separate_task_without_a_usable_plan_is_never_graded(
    plan: dict[str, Any] | None, verifier: dict[str, Any], message: str
) -> None:
    """There is no fallback to grading in the agent's sandbox."""
    state = Mock(spec=TaskState)
    state.metadata = {
        "tests_dir": "/nonexistent",
        "test_path": "/nonexistent/test.sh",
        "harbor_config": {"verifier": verifier},
    }
    if plan is not None:
        state.metadata["verifier_plan"] = plan

    with pytest.raises(VerifierEnvironmentError, match=message):
        await harbor_scorer()(state, Mock(spec=Target))


IN_WORK_TEST_SH = """\
#!/bin/sh
if [ "$(pwd -P)" = "$(cd "$SANDBOX_ROOT/work" && pwd -P)" ] \\
    && [ "$(cat "$SANDBOX_ROOT/app/answer.txt")" = 42 ]; then
  echo 1 > "$SANDBOX_ROOT/logs/verifier/reward.txt"
else
  echo 0 > "$SANDBOX_ROOT/logs/verifier/reward.txt"
fi
"""


class _WorkIsAFile(FakeProvider):
    """A verifier whose image has a regular file at ``/work``."""

    def __init__(self, root: Path, ids: tuple[str, str] = ("1000", "1000")) -> None:
        super().__init__(root, ids)
        self.path("/work").write_text("not a directory", encoding="utf-8")


class _StaleTests(FakeProvider):
    """A verifier whose image holds a file in ``/tests`` the task does not have."""

    def __init__(self, root: Path, ids: tuple[str, str] = ("1000", "1000")) -> None:
        super().__init__(root, ids)
        self.path("/tests").mkdir()
        self.path("/tests/stale.sh").write_text("exit 0\n", encoding="utf-8")


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("table", ["environment", "verifier.environment"])
def test_configured_working_directory_the_image_lacks_is_made(
    tmp_path: Path, table: str
) -> None:
    """The directory may be in the agent's image and not in the verifier's."""
    task_dir = make_separate_task(
        tmp_path, toml=f'[{table}]\nworkdir = "/work"\n', test_sh=IN_WORK_TEST_SH
    )

    score = _score(_run(task_dir, tmp_path))

    assert score.value == 1.0
    assert score.metadata["evidence_incomplete"] is False


@NEEDS_POSIX_HOST
def test_working_directory_that_cannot_be_made_outside_an_artifact_is_an_error(
    tmp_path: Path,
) -> None:
    """What is in the way there is the image's, so the sample is not graded."""
    FakeProvider.verifier_class = _WorkIsAFile
    task_dir = make_separate_task(tmp_path, toml='[environment]\nworkdir = "/work"\n')

    log = _run(task_dir, tmp_path)

    assert log.samples and log.samples[0].error is not None
    assert "make the directory /work again" in log.samples[0].error.message
    assert not log.samples[0].scores


@NEEDS_POSIX_HOST
def test_value_the_task_wrote_for_the_script_wins_over_one_of_the_same_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``[verifier.env]`` wins, whichever of the two is read from the host."""
    monkeypatch.setenv("HOST_FIRST", JUDGE_KEY)
    monkeypatch.setenv("HOST_SECOND", ENV_KEY)
    task_dir = make_separate_task(
        tmp_path,
        toml=(
            '[verifier.env]\nFIRST = "written"\nSECOND = "${HOST_SECOND}"\n'
            "[verifier.environment.env]\n"
            'FIRST = "${HOST_FIRST}"\nSECOND = "container"\n'
        ),
        test_sh=(
            "#!/bin/sh\n"
            f'if [ "$FIRST" = written ] && [ "$SECOND" = {ENV_KEY} ]; then\n'
            '  echo 1 > "$SANDBOX_ROOT/logs/verifier/reward.txt"\n'
            "else\n"
            '  echo 0 > "$SANDBOX_ROOT/logs/verifier/reward.txt"\n'
            "fi\n"
        ),
    )

    log = _run(task_dir, tmp_path, host_env_allow="HOST_FIRST,HOST_SECOND")
    assert _score(log).value == 1.0

    [verifier] = FakeProvider.verifiers()
    [(_, stdin, exec_env)] = [
        io for io in verifier.exec_io if len(io[0]) == 3 and "if [ -x" in io[0][2]
    ]
    # The host value that lost is sent by neither route, and the container's
    # value that lost is not set beside the host value that won.
    assert exec_env["FIRST"] == "written" and "SECOND" not in exec_env
    assert isinstance(stdin, str) and ENV_KEY in stdin and JUDGE_KEY not in stdin


@NEEDS_POSIX_HOST
def test_tests_in_the_verifier_are_the_task_s_and_readable(tmp_path: Path) -> None:
    """What the image had in ``/tests`` is gone, and any user can read the rest."""
    FakeProvider.verifier_class = _StaleTests

    assert _score(_run(make_separate_task(tmp_path), tmp_path)).value == 1.0

    [verifier] = FakeProvider.verifiers()
    assert sorted(p.name for p in verifier.path("/tests").iterdir()) == ["test.sh"]
    assert ["sh", "-c", "chmod -R a+rX /tests"] in [cmd for cmd, _ in verifier.calls]

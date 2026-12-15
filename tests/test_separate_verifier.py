"""End-to-end tests of separate-mode scoring, on a provider that runs locally."""

import json
import logging
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any, override
from unittest.mock import Mock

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
from inspect_ai.scorer import Target
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import (
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    sandbox,
    sandboxenv,
)
from inspect_harbor._harbor import verifier_sandbox
from inspect_harbor._harbor.artifact_transfer import VerifierEnvironmentError
from inspect_harbor._harbor.scorer import harbor_scorer
from inspect_harbor._harbor.task import harbor
from inspect_harbor._harbor.verifier_plan import ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR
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
    **kwargs: Any,
) -> EvalLog:
    [log] = eval(
        harbor(path=task_dir, sandbox_env_name=FAKE_PROVIDER),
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
        if "then /tests/test.sh;" in cmd[2]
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

    log = _run(task_dir, tmp_path)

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
def test_test_dir_default_gives_way_to_the_task(
    tmp_path: Path, toml: str, seen: str
) -> None:
    """``TEST_DIR`` is ``/tests`` only when the task does not set it."""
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


@NEEDS_POSIX_HOST
def test_scorer_repeats_the_allowlist_refusal_for_a_sample_not_loaded_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task built while the opt-in was set is not graded once it is unset."""
    monkeypatch.setenv("HOST_JUDGE_KEY", JUDGE_KEY)
    monkeypatch.setenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR, "1")
    task_dir = make_separate_task(
        tmp_path,
        toml=(
            '[verifier.env]\nJUDGE_KEY = "${HOST_JUDGE_KEY}"\n'
            '[verifier.environment]\nnetwork_mode = "allowlist"\n'
            'allowed_hosts = ["api.example.com"]\n'
        ),
    )
    task = harbor(path=task_dir, sandbox_env_name=FAKE_PROVIDER)
    monkeypatch.delenv(ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR)

    [log] = eval(
        task,
        model="mockllm/model",
        solver=_write_answer("42"),
        log_dir=str(tmp_path / "logs"),
        display="none",
    )

    assert log.status == "error" and log.error is not None
    assert ALLOW_UNENFORCED_ALLOWLIST_ENV_VAR in log.error.message
    assert "HOST_JUDGE_KEY" in log.error.message
    assert JUDGE_KEY not in log.model_dump_json()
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

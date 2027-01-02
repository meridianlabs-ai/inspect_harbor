"""Tests for Harbor scorer."""

import json
import logging
import math
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import anyio
import anyio.lowlevel
import pytest
from inspect_ai._util.registry import RegistryInfo
from inspect_ai.event import InfoEvent, SandboxEvent, SpanBeginEvent, SpanEndEvent
from inspect_ai.log._samples import (
    _sample_active,  # pyright: ignore[reportPrivateUsage]
)
from inspect_ai.log._transcript import Transcript, init_transcript, transcript
from inspect_ai.scorer import Score, Target
from inspect_ai.solver import TaskState
from inspect_ai.util import (
    ExecResult,
    LimitExceededError,
    SandboxEnvironment,
    SandboxUnavailableError,
)
from inspect_ai.util._sandbox import SandboxConnection, SandboxTimeoutError
from inspect_ai.util._sandbox.context import (
    sandbox_default_context_var,
    sandbox_environments_context_var,
)
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_ai.util._sandbox.docker.util import ComposeProject
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy
from inspect_harbor._harbor.artifact_transfer import _CLEAR_SCRIPT
from inspect_harbor._harbor.sandbox_utils import (
    cleanup_sandbox_directories,
    copy_directory_to_sandbox,
    live_provider_name,
    resolve_env_vars,
    resolve_env_vars_with_sources,
)
from inspect_harbor._harbor.scorer import (
    CopyTestsDirError,
    RewardFileEmptyError,
    RewardFileNotFoundError,
    VerifierExecError,
    VerifierOutputParseError,
    _parse_reward_file,
    _run_command,
    _run_test_script,
    _scrub,
    harbor_scorer,
)

REWARD_TXT = "/logs/verifier/reward.txt"
REWARD_JSON = "/logs/verifier/reward.json"
CLEAR_TESTS = ["sh", "-c", _CLEAR_SCRIPT, "sh", "/tests"]
CHMOD_TEST = ["chmod", "+x", "/tests/test.sh"]
# The command as text: a change to ``_run_command`` has to show up here.
_RUN_BODY = (
    "if [ -x /tests/test.sh ]; then "
    "IFS= read -r _inspect_harbor_first_line < /tests/test.sh; "
    "case \"$_inspect_harbor_first_line\" in '#!'*) /tests/test.sh ;; "
    "*) if command -v bash >/dev/null 2>&1; "
    "then bash -c '\"$0\"' /tests/test.sh; else /tests/test.sh; fi ;; esac; "
    "else bash /tests/test.sh; fi"
)
# Only bash runs this line; dash stops at ``[[``.
_BASH_ONLY = '[[ -n "$BASH_VERSION" ]] && echo bash'
# Without a [verifier].user the chmod rides in the same exec as the run.
RUN_TEST = ["sh", "-c", f"chmod +x /tests/test.sh 2>/dev/null; {_RUN_BODY}"]
# With one, the chmod is a separate root exec (CHMOD_TEST) like Harbor's.
RUN_TEST_AS_USER = ["sh", "-c", _RUN_BODY]


def _reader(files: dict[str, str]) -> Any:
    """A ``sandbox().read_file`` stand-in: ``files`` exist, anything else is missing."""

    async def read_file(path: str) -> str:
        if path in files:
            return files[path]
        raise FileNotFoundError(path)

    return read_file


@pytest.mark.asyncio
async def test_parse_reward_txt_valid():
    """Test parsing valid reward.txt with float value."""
    mock_sandbox = Mock()
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "0.85"}))

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        reward_value, reward_dict = await _parse_reward_file(exit_code=0)

        assert reward_value == 0.85
        assert reward_dict is None
        # reward.json is consulted first, like Harbor, then reward.txt.
        assert [c.args[0] for c in mock_sandbox.read_file.call_args_list] == [
            REWARD_JSON,
            REWARD_TXT,
        ]


@pytest.mark.asyncio
async def test_parse_reward_txt_empty():
    """Test parsing empty reward.txt raises RewardFileEmptyError."""
    mock_sandbox = Mock()
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "   "}))

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with pytest.raises(RewardFileEmptyError, match="Reward file is empty"):
            await _parse_reward_file(exit_code=0)


@pytest.mark.asyncio
async def test_parse_reward_txt_invalid():
    """Test parsing reward.txt with invalid content raises VerifierOutputParseError."""
    mock_sandbox = Mock()
    mock_sandbox.read_file = AsyncMock(
        side_effect=_reader({REWARD_TXT: "not a number"})
    )

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with pytest.raises(
            VerifierOutputParseError, match="Failed to parse reward.txt as float"
        ):
            await _parse_reward_file(exit_code=0)


@pytest.mark.asyncio
async def test_parse_reward_json_with_reward_key():
    """Test parsing reward.json with 'reward' key."""
    mock_sandbox = Mock()
    mock_sandbox.read_file = AsyncMock(
        side_effect=_reader({REWARD_JSON: json.dumps({"reward": 1.0, "other": 0.5})})
    )

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        reward_value, reward_dict = await _parse_reward_file(exit_code=0)

        assert reward_value == 1.0
        assert reward_dict == {"reward": 1.0, "other": 0.5}


@pytest.mark.asyncio
async def test_parse_reward_json_with_other_keys():
    """Test parsing reward.json with other keys (uses first value)."""
    mock_sandbox = Mock()
    mock_sandbox.read_file = AsyncMock(
        side_effect=_reader({REWARD_JSON: json.dumps({"score": 0.75})})
    )

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        reward_value, reward_dict = await _parse_reward_file(exit_code=0)

        assert reward_value == 0.75
        assert reward_dict == {"score": 0.75}


@pytest.mark.asyncio
async def test_parse_reward_json_empty():
    """Test parsing empty reward.json raises RewardFileEmptyError."""
    mock_sandbox = Mock()
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_JSON: "   "}))

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with pytest.raises(RewardFileEmptyError, match="Reward file is empty"):
            await _parse_reward_file(exit_code=0)


@pytest.mark.asyncio
async def test_parse_reward_json_invalid():
    """Test parsing invalid reward.json raises VerifierOutputParseError."""
    mock_sandbox = Mock()
    mock_sandbox.read_file = AsyncMock(
        side_effect=_reader({REWARD_JSON: "not valid json"})
    )

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with pytest.raises(
            VerifierOutputParseError, match="Failed to parse reward.json"
        ):
            await _parse_reward_file(exit_code=0)


@pytest.mark.asyncio
async def test_parse_reward_neither_file_exists():
    """Test neither reward file exists raises RewardFileNotFoundError."""
    mock_sandbox = Mock()
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({}))

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with pytest.raises(
            RewardFileNotFoundError, match="No reward file found.*exit code was 1"
        ):
            await _parse_reward_file(exit_code=1)


@pytest.mark.asyncio
async def test_copy_directory_to_sandbox(tmp_path: Path):
    """Test copying directory to sandbox."""
    test_dir = tmp_path / "tests"
    test_dir.mkdir()
    (test_dir / "test.sh").write_text("#!/bin/bash\necho 'test'", encoding="utf-8")
    (test_dir / "test.py").write_text("import pytest", encoding="utf-8")

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()

    with patch(
        "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
    ):
        await copy_directory_to_sandbox(test_dir, "/tests")

        assert mock_sandbox.write_file.call_count == 2

        calls = mock_sandbox.write_file.call_args_list
        calls_dict = {call[0][0]: call[0][1] for call in calls}

        # All files copied as bytes
        assert "/tests/test.sh" in calls_dict
        assert isinstance(calls_dict["/tests/test.sh"], bytes)
        assert "/tests/test.py" in calls_dict
        assert isinstance(calls_dict["/tests/test.py"], bytes)


@pytest.mark.asyncio
async def test_copy_nested_directory_to_sandbox(tmp_path: Path):
    """Test copying nested directory structure to sandbox."""
    test_dir = tmp_path / "tests"
    test_dir.mkdir()
    (test_dir / "test.sh").write_text("#!/bin/bash", encoding="utf-8")

    nested_dir = test_dir / "utils"
    nested_dir.mkdir()
    (nested_dir / "helper.py").write_text("def helper(): pass", encoding="utf-8")

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()

    with patch(
        "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
    ):
        await copy_directory_to_sandbox(test_dir, "/tests")

        assert mock_sandbox.write_file.call_count == 2

        calls = mock_sandbox.write_file.call_args_list
        calls_dict = {call[0][0]: call[0][1] for call in calls}

        # All files copied as bytes
        assert "/tests/test.sh" in calls_dict
        assert isinstance(calls_dict["/tests/test.sh"], bytes)
        assert "/tests/utils/helper.py" in calls_dict
        assert isinstance(calls_dict["/tests/utils/helper.py"], bytes)


@pytest.mark.asyncio
async def test_copy_binary_files_to_sandbox(tmp_path: Path):
    """Test copying text and binary files to sandbox."""
    test_dir = tmp_path / "tests"
    test_dir.mkdir()

    # Create a text file
    text_content = b"This is a text file"
    (test_dir / "readme.txt").write_bytes(text_content)

    # Create a binary file (simulated PNG header)
    binary_content = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00"
    (test_dir / "image.png").write_bytes(binary_content)

    # Create another binary file (simulated compiled Python)
    pyc_content = b"\x42\x0d\x0d\x0a\x00\x00\x00\x00"
    (test_dir / "module.pyc").write_bytes(pyc_content)

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()

    with patch(
        "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
    ):
        await copy_directory_to_sandbox(test_dir, "/tests")

        # Should copy all 3 files
        assert mock_sandbox.write_file.call_count == 3

        calls = mock_sandbox.write_file.call_args_list
        calls_dict = {call[0][0]: call[0][1] for call in calls}

        # Verify all files copied as bytes
        assert "/tests/readme.txt" in calls_dict
        assert calls_dict["/tests/readme.txt"] == text_content
        assert isinstance(calls_dict["/tests/readme.txt"], bytes)

        assert "/tests/image.png" in calls_dict
        assert calls_dict["/tests/image.png"] == binary_content
        assert isinstance(calls_dict["/tests/image.png"], bytes)

        assert "/tests/module.pyc" in calls_dict
        assert calls_dict["/tests/module.pyc"] == pyc_content
        assert isinstance(calls_dict["/tests/module.pyc"], bytes)


@pytest.mark.asyncio
async def test_cleanup_sandbox_directories():
    """Test cleanup removes specified directories."""
    mock_sandbox = Mock()
    mock_exec_result = Mock()
    mock_exec_result.success = True
    mock_sandbox.exec = AsyncMock(return_value=mock_exec_result)

    with patch(
        "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
    ):
        await cleanup_sandbox_directories("/tests", "/logs/verifier")

        # Should call rm -rf for both directories
        assert mock_sandbox.exec.call_count == 2
        calls = mock_sandbox.exec.call_args_list

        # Check /tests directory removal
        assert calls[0][0][0] == ["rm", "-rf", "/tests"]

        # Check /logs/verifier directory removal
        assert calls[1][0][0] == ["rm", "-rf", "/logs/verifier"]


class _ProviderError(Exception):
    """Stands in for a provider client error outside the builtin hierarchy."""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [RuntimeError("Sandbox exec failed"), _ProviderError("client error")]
)
async def test_cleanup_sandbox_directories_handles_errors(error: Exception):
    """Test cleanup handles errors gracefully without raising exceptions."""
    mock_sandbox = Mock()
    # Simulate exec failures
    mock_sandbox.exec = AsyncMock(side_effect=error)

    with patch(
        "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
    ):
        # Should not raise exception
        await cleanup_sandbox_directories("/tests", "/logs/verifier")

        # Should still attempt both cleanups despite errors
        assert mock_sandbox.exec.call_count == 2


@pytest.mark.asyncio
async def test_cleanup_sandbox_directories_partial_failure():
    """Test cleanup continues even if first removal fails."""
    mock_sandbox = Mock()
    # First call fails, second succeeds
    mock_exec_success = Mock()
    mock_exec_success.success = True
    mock_sandbox.exec = AsyncMock(
        side_effect=[OSError("Permission denied"), mock_exec_success]
    )

    with patch(
        "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
    ):
        # Should not raise exception
        await cleanup_sandbox_directories("/tests", "/logs/verifier")

        # Should attempt both cleanups
        assert mock_sandbox.exec.call_count == 2


@pytest.mark.asyncio
async def test_harbor_scorer_stores_reward_dict_in_metadata(tmp_path: Path):
    """Test that harbor_scorer stores reward_dict in Score.metadata when using JSON."""
    # Create temporary test directory
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    # Setup mock state
    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
    }

    mock_target = Mock(spec=Target)

    # Setup mock sandbox
    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()

    # Mock exec for test script execution
    mock_exec_result = Mock()
    mock_exec_result.returncode = 0
    mock_exec_result.stdout = "test output"
    mock_exec_result.stderr = ""
    mock_sandbox.exec = AsyncMock(return_value=mock_exec_result)

    # Mock reward file reading - return JSON with multiple keys
    reward_json = {"reward": 0.8, "accuracy": 0.9, "completion": 0.7}
    mock_sandbox.read_file = AsyncMock(
        side_effect=_reader({REWARD_JSON: json.dumps(reward_json)})
    )

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ):
            scorer = harbor_scorer()
            result = await scorer(mock_state, mock_target)

            # Verify scoring completed successfully
            assert result is not None
            assert result.value == 0.8
            assert result.answer == "PASS"
            assert result.metadata is not None
            assert result.metadata["reward_dict"] == reward_json


@pytest.mark.asyncio
async def test_scorer_missing_tests_dir_metadata():
    """Test scorer raises error when tests_dir metadata is missing."""
    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {}  # Missing tests_dir
    mock_target = Mock(spec=Target)

    scorer = harbor_scorer()

    with pytest.raises(CopyTestsDirError, match="tests_dir not found in metadata"):
        await scorer(mock_state, mock_target)


@pytest.mark.asyncio
async def test_scorer_missing_test_path_metadata():
    """Test scorer raises error when test_path metadata is missing."""
    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {"tests_dir": "/some/path"}  # Missing test_path
    mock_target = Mock(spec=Target)

    scorer = harbor_scorer()

    with pytest.raises(CopyTestsDirError, match="test_path not found in metadata"):
        await scorer(mock_state, mock_target)


@pytest.mark.asyncio
async def test_scorer_tests_directory_not_found():
    """Test scorer raises error when tests directory doesn't exist."""
    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": "/nonexistent/tests",
        "test_path": "/nonexistent/tests/test.sh",
    }
    mock_target = Mock(spec=Target)

    scorer = harbor_scorer()

    with pytest.raises(CopyTestsDirError, match="Tests directory not found"):
        await scorer(mock_state, mock_target)


@pytest.mark.asyncio
async def test_scorer_test_path_not_relative_to_tests_dir(tmp_path: Path):
    """Test scorer raises error when test_path is not relative to tests_dir."""
    # Create a real tests directory
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()

    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": "/completely/different/path/test.sh",  # Not relative
    }
    mock_target = Mock(spec=Target)

    scorer = harbor_scorer()

    with pytest.raises(
        CopyTestsDirError,
        match="Test path .* is not relative to tests directory",
    ):
        await scorer(mock_state, mock_target)


@pytest.mark.asyncio
async def test_harbor_scorer_calls_cleanup_after_scoring(tmp_path: Path):
    """Test that harbor_scorer calls cleanup after scoring completes."""
    # Create temporary test directory
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    # Setup mock state
    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
    }

    mock_target = Mock(spec=Target)

    # Setup mock sandbox
    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()

    # Mock exec for test script execution
    mock_exec_result = Mock()
    mock_exec_result.returncode = 0
    mock_exec_result.stdout = "test output"
    mock_exec_result.stderr = ""

    # Track exec calls: first for test script, then for cleanup (2 rm calls)
    exec_calls: list[list[str]] = []

    async def track_exec(cmd: list[str], **_kwargs: object) -> Mock:
        exec_calls.append(cmd)
        return mock_exec_result

    mock_sandbox.exec = AsyncMock(side_effect=track_exec)

    # Mock reward file reading
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ):
            scorer = harbor_scorer()
            result = await scorer(mock_state, mock_target)

            # Verify scoring completed successfully
            assert result is not None
            assert result.value == 1.0
            assert result.answer == "PASS"
            assert result.metadata is None  # reward.txt returns None for reward_dict

            # Verify cleanup was called AFTER scoring. Sequence:
            # clear /tests, mkdir /logs/agent, /logs/verifier and /logs/artifacts,
            # run test.sh (chmod + direct exec),
            # rm /tests, rm /logs/verifier, rm /logs/artifacts.
            assert exec_calls[0] == CLEAR_TESTS
            assert exec_calls[1] == ["mkdir", "-p", "/logs/agent"]
            assert exec_calls[2] == ["mkdir", "-p", "/logs/verifier"]
            assert exec_calls[3] == [
                "sh",
                "-c",
                "mkdir -p /logs/artifacts && chmod 0777 /logs/artifacts",
            ]
            assert exec_calls[4] == RUN_TEST
            assert exec_calls[5] == ["rm", "-rf", "/tests"]
            assert exec_calls[6] == ["rm", "-rf", "/logs/verifier"]
            assert exec_calls[7] == ["rm", "-rf", "/logs/artifacts"]
            assert len(exec_calls) == 8


@pytest.mark.asyncio
async def test_harbor_scorer_injects_default_test_dir(tmp_path: Path):
    """Harbor's scorer always copies tests to /tests, so test scripts can rely on TEST_DIR=/tests being set even when a task's [verifier.env] is empty.

    Task-supplied verifier.env values override the defaults.
    """
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    async def run_scorer(
        verifier_env: dict[str, str] | None,
    ) -> dict[str, str] | None:
        """Run the scorer and return the env dict passed to the test exec."""
        mock_state = Mock(spec=TaskState)
        mock_state.metadata = {
            "tests_dir": str(tests_dir),
            "test_path": str(test_script),
            "verifier_timeout_sec": 60,
        }
        if verifier_env is not None:
            mock_state.metadata["verifier_env"] = verifier_env

        mock_target = Mock(spec=Target)
        mock_sandbox = Mock()
        mock_sandbox.write_file = AsyncMock()
        mock_exec_result = Mock(returncode=0, stdout="", stderr="")

        captured: dict[str, dict[str, str] | None] = {"env": None}

        async def capture_exec(cmd: list[str], **kwargs: object) -> Mock:
            # The test-script exec is the one we want to inspect.
            if cmd == RUN_TEST:
                captured["env"] = kwargs.get("env")  # type: ignore[assignment]
            return mock_exec_result

        mock_sandbox.exec = AsyncMock(side_effect=capture_exec)
        mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

        with (
            patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox),
            patch(
                "inspect_harbor._harbor.sandbox_utils.sandbox",
                return_value=mock_sandbox,
            ),
        ):
            await harbor_scorer()(mock_state, mock_target)
        return captured["env"]

    # No verifier.env supplied → defaults applied.
    env = await run_scorer(verifier_env=None)
    assert env is not None and env.get("TEST_DIR") == "/tests"

    # Empty verifier.env → defaults still applied.
    env = await run_scorer(verifier_env={})
    assert env is not None and env.get("TEST_DIR") == "/tests"

    # User-supplied TEST_DIR overrides the default.
    env = await run_scorer(verifier_env={"TEST_DIR": "/custom/path"})
    assert env is not None and env["TEST_DIR"] == "/custom/path"

    # Extra user-supplied vars are passed alongside the defaults.
    env = await run_scorer(verifier_env={"MY_VAR": "value"})
    assert env is not None
    assert env["TEST_DIR"] == "/tests"
    assert env["MY_VAR"] == "value"


def test_resolve_env_vars_with_template(monkeypatch: pytest.MonkeyPatch):
    """Test resolving environment variables with ${VAR} template syntax."""
    monkeypatch.setenv("TEST_API_KEY", "sk-test-123")
    monkeypatch.setenv("TEST_MODEL", "gpt-4")

    env_dict = {
        "OPENAI_API_KEY": "${TEST_API_KEY}",
        "MODEL_NAME": "${TEST_MODEL}",
    }

    resolved = resolve_env_vars(
        env_dict,
        allow=frozenset({"TEST_API_KEY", "TEST_MODEL"}),
        table="[verifier].env",
    )

    assert resolved["OPENAI_API_KEY"] == "sk-test-123"
    assert resolved["MODEL_NAME"] == "gpt-4"


def test_resolve_env_vars_with_literal():
    """Test resolving environment variables with literal (non-template) values."""
    env_dict = {
        "OPENAI_API_KEY": "sk-literal-key",
        "MODEL_NAME": "gpt-4o",
        "TIMEOUT": "300",
    }

    resolved = resolve_env_vars(env_dict, allow=frozenset(), table="[verifier].env")

    assert resolved["OPENAI_API_KEY"] == "sk-literal-key"
    assert resolved["MODEL_NAME"] == "gpt-4o"
    assert resolved["TIMEOUT"] == "300"


def test_resolve_env_vars_mixed(monkeypatch: pytest.MonkeyPatch):
    """Test resolving mix of template and literal values."""
    monkeypatch.setenv("TEST_KEY", "secret-value")

    env_dict = {
        "API_KEY": "${TEST_KEY}",
        "MODEL": "gpt-4o",
        "TIMEOUT": "600",
    }

    resolved = resolve_env_vars(
        env_dict, allow=frozenset({"TEST_KEY"}), table="[verifier].env"
    )

    assert resolved["API_KEY"] == "secret-value"
    assert resolved["MODEL"] == "gpt-4o"
    assert resolved["TIMEOUT"] == "600"


def test_resolve_env_vars_missing_variable():
    """Test that a missing allowed environment variable raises ValueError."""
    env_dict = {"API_KEY": "${NONEXISTENT_VAR}"}

    with pytest.raises(
        ValueError, match="Environment variable 'NONEXISTENT_VAR' not found"
    ):
        resolve_env_vars(
            env_dict, allow=frozenset({"NONEXISTENT_VAR"}), table="[verifier].env"
        )


def test_resolve_env_vars_empty_dict():
    """Test resolving empty dictionary returns empty dictionary."""
    resolved = resolve_env_vars({}, allow=frozenset(), table="[verifier].env")
    assert resolved == {}


def test_resolve_env_vars_default_syntax(monkeypatch: pytest.MonkeyPatch):
    """An allowed ``${VAR:-default}`` uses the host value when set, else the default."""
    monkeypatch.setenv("SET_VAR", "from-host")
    monkeypatch.delenv("UNSET_VAR", raising=False)

    resolved = resolve_env_vars(
        {
            "FROM_HOST": "${SET_VAR:-fallback}",
            "FROM_DEFAULT": "${UNSET_VAR:-fallback}",
            "EMPTY_DEFAULT": "${UNSET_VAR:-}",
        },
        allow=frozenset({"SET_VAR", "UNSET_VAR"}),
        table="[verifier].env",
    )

    assert resolved["FROM_HOST"] == "from-host"
    assert resolved["FROM_DEFAULT"] == "fallback"
    assert resolved["EMPTY_DEFAULT"] == ""


@pytest.mark.asyncio
async def test_harbor_scorer_no_verifier_env(tmp_path: Path):
    """Test that harbor_scorer works when verifier_env is not in metadata."""
    # Create temporary test directory
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    # Setup mock state WITHOUT verifier_env
    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
    }

    mock_target = Mock(spec=Target)

    # Setup mock sandbox
    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()

    # Track exec calls
    exec_calls: list[dict[str, Any]] = []

    async def track_exec(cmd: list[str], **kwargs: object) -> Mock:
        exec_calls.append({"cmd": cmd, "kwargs": kwargs})
        mock_result = Mock()
        mock_result.returncode = 0
        mock_result.stdout = "test output"
        mock_result.stderr = ""
        return mock_result

    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ):
            scorer = harbor_scorer()
            result = await scorer(mock_state, mock_target)

            # Verify scoring completed successfully
            assert result is not None
            assert result.value == 1.0

            test_exec_call = next(
                call for call in exec_calls if call["cmd"] == RUN_TEST
            )

            # No verifier_env in metadata, but defaults (TEST_DIR) are injected.
            assert "env" in test_exec_call["kwargs"]
            assert test_exec_call["kwargs"]["env"] == {"TEST_DIR": "/tests"}


@pytest.mark.asyncio
async def test_harbor_scorer_empty_verifier_env(tmp_path: Path):
    """Test that harbor_scorer handles empty verifier_env dict."""
    # Create temporary test directory
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    # Setup mock state with empty verifier_env
    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
        "verifier_env": {},
    }

    mock_target = Mock(spec=Target)

    # Setup mock sandbox
    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()

    # Track exec calls
    exec_calls: list[dict[str, Any]] = []

    async def track_exec(cmd: list[str], **kwargs: object) -> Mock:
        exec_calls.append({"cmd": cmd, "kwargs": kwargs})
        mock_result = Mock()
        mock_result.returncode = 0
        mock_result.stdout = "test output"
        mock_result.stderr = ""
        return mock_result

    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ):
            scorer = harbor_scorer()
            result = await scorer(mock_state, mock_target)

            # Verify scoring completed successfully
            assert result is not None
            assert result.value == 1.0

            test_exec_call = next(
                call for call in exec_calls if call["cmd"] == RUN_TEST
            )

            # Empty verifier_env, but defaults (TEST_DIR) are still injected.
            assert "env" in test_exec_call["kwargs"]
            assert test_exec_call["kwargs"]["env"] == {"TEST_DIR": "/tests"}


@pytest.mark.asyncio
async def test_harbor_scorer_runs_verifier_collect(tmp_path: Path) -> None:
    """Collect hooks run after the log directories exist and before the test script."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
        "agent_user": "agent",
        "harbor_config": {
            "verifier": {
                "collect": [
                    {
                        "command": "git diff HEAD > /logs/artifacts/model.patch",
                        "timeout_sec": 120,
                        "user": None,
                    }
                ],
            },
        },
    }
    mock_target = Mock(spec=Target)

    exec_calls: list[dict[str, Any]] = []

    async def track_exec(cmd: list[str], **kwargs: Any) -> Mock:
        exec_calls.append({"cmd": cmd, "kwargs": kwargs})
        result = Mock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()
    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=mock_sandbox,
        ),
    ):
        await harbor_scorer()(mock_state, mock_target)

    cmds = [call["cmd"] for call in exec_calls]
    assert cmds[0] == CLEAR_TESTS
    assert cmds[1] == ["mkdir", "-p", "/logs/agent"]
    assert cmds[2] == ["mkdir", "-p", "/logs/verifier"]
    assert cmds[3] == [
        "sh",
        "-c",
        "mkdir -p /logs/artifacts && chmod 0777 /logs/artifacts",
    ]
    assert exec_calls[4]["cmd"] == [
        "bash",
        "-c",
        "git diff HEAD > /logs/artifacts/model.patch",
    ]
    # hook.user is None -> no agent_user fallback, timeout from the hook config,
    # no workdir configured -> cwd None (container WORKDIR), as in Harbor
    assert exec_calls[4]["kwargs"]["user"] is None
    assert exec_calls[4]["kwargs"]["timeout"] == 120
    assert exec_calls[4]["kwargs"]["cwd"] is None
    assert cmds[5] == RUN_TEST


@pytest.mark.asyncio
async def test_harbor_scorer_collect_coerces_int_user(tmp_path: Path) -> None:
    """An integer ``user`` UID from task.toml is coerced to a str for exec."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
        "harbor_config": {
            "verifier": {
                "collect": [{"command": "echo hi", "user": 1000}],
            },
        },
    }
    mock_target = Mock(spec=Target)

    exec_calls: list[dict[str, Any]] = []

    async def track_exec(cmd: list[str], **kwargs: Any) -> Mock:
        exec_calls.append({"cmd": cmd, "kwargs": kwargs})
        result = Mock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()
    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=mock_sandbox,
        ),
    ):
        await harbor_scorer()(mock_state, mock_target)

    hook_call = next(call for call in exec_calls if call["cmd"][:2] == ["bash", "-c"])
    assert hook_call["kwargs"]["user"] == "1000"


@pytest.mark.asyncio
async def test_harbor_scorer_shared_mode_no_reset(tmp_path: Path) -> None:
    """A shared-mode task with collect + base_commit does not reset the repo."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
        "harbor_config": {
            "metadata": {"base_commit_hash": "abc123"},
            # No environment_mode / environment -> resolves to "shared".
            "verifier": {
                "collect": [{"command": "echo collect"}],
            },
        },
    }
    mock_target = Mock(spec=Target)

    exec_calls: list[list[str]] = []

    async def track_exec(cmd: list[str], **_kwargs: object) -> Mock:
        exec_calls.append(cmd)
        result = Mock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()
    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=mock_sandbox,
        ),
    ):
        await harbor_scorer()(mock_state, mock_target)

    # Collect runs, but no git reset is issued, and the artifacts dir is cleaned
    # up afterwards so a later attempt can't grade a stale artifact.
    assert ["bash", "-c", "echo collect"] in exec_calls
    assert not any("git checkout" in " ".join(cmd) for cmd in exec_calls)
    assert ["rm", "-rf", "/logs/artifacts"] in exec_calls


@pytest.mark.asyncio
async def test_harbor_scorer_skips_non_main_service_collect(tmp_path: Path) -> None:
    """Collect hooks targeting a sidecar service are skipped (only main is reachable)."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
        "harbor_config": {
            "verifier": {
                "collect": [
                    {"command": "pg_dump db", "service": "db"},
                    {"command": "echo main", "service": "main"},
                ],
            },
        },
    }
    mock_target = Mock(spec=Target)

    exec_calls: list[list[str]] = []

    async def track_exec(cmd: list[str], **_kwargs: object) -> Mock:
        exec_calls.append(cmd)
        result = Mock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()
    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=mock_sandbox,
        ),
    ):
        await harbor_scorer()(mock_state, mock_target)

    assert ["bash", "-c", "echo main"] in exec_calls
    assert ["bash", "-c", "pg_dump db"] not in exec_calls


@pytest.mark.asyncio
async def test_harbor_scorer_skips_empty_collect(tmp_path: Path) -> None:
    """Empty or missing collect steps don't produce extra exec calls."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
        "harbor_config": {"verifier": {"collect": []}},
    }
    mock_target = Mock(spec=Target)

    exec_calls: list[list[str]] = []

    async def track_exec(cmd: list[str], **_kwargs: object) -> Mock:
        exec_calls.append(cmd)
        result = Mock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()
    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=mock_sandbox,
        ),
    ):
        await harbor_scorer()(mock_state, mock_target)

    # No collect exec — straight from mkdir to test script
    assert exec_calls[0] == CLEAR_TESTS
    assert exec_calls[1] == ["mkdir", "-p", "/logs/agent"]
    assert exec_calls[2] == ["mkdir", "-p", "/logs/verifier"]
    assert exec_calls[3] == [
        "sh",
        "-c",
        "mkdir -p /logs/artifacts && chmod 0777 /logs/artifacts",
    ]
    assert exec_calls[4] == RUN_TEST


def _collect_state(
    tests_dir: Path, test_script: Path, harbor_config: dict[str, Any]
) -> Mock:
    state = Mock(spec=TaskState)
    state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
        "harbor_config": harbor_config,
    }
    return state


@pytest.mark.asyncio
async def test_harbor_scorer_collect_timeout_is_best_effort(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A hook that times out (the sandbox raises) is logged and scoring continues."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")
    mock_state = _collect_state(
        tests_dir,
        test_script,
        {"verifier": {"collect": [{"command": "sleep 999", "timeout_sec": 1}]}},
    )

    exec_calls: list[list[str]] = []

    async def track_exec(cmd: list[str], **_kwargs: object) -> Mock:
        exec_calls.append(cmd)
        if cmd[:2] == ["bash", "-c"]:
            raise TimeoutError("Command timed out after 1 seconds")
        result = Mock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()
    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=mock_sandbox,
        ),
        caplog.at_level(logging.WARNING, logger="inspect_harbor._harbor.scorer"),
    ):
        score = await harbor_scorer()(mock_state, Mock(spec=Target))

    assert score is not None
    assert score.value == 1.0
    assert RUN_TEST in exec_calls
    assert any("hook failed to run" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_harbor_scorer_collect_uses_environment_workdir(tmp_path: Path) -> None:
    """Hooks run in ``environment.workdir`` when set, matching Harbor's exec default."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")
    mock_state = _collect_state(
        tests_dir,
        test_script,
        {
            "environment": {"workdir": "/workspace/repo"},
            "verifier": {
                "collect": [{"command": "git diff HEAD > /logs/artifacts/model.patch"}]
            },
        },
    )

    exec_calls: list[dict[str, Any]] = []

    async def track_exec(cmd: list[str], **kwargs: Any) -> Mock:
        exec_calls.append({"cmd": cmd, "kwargs": kwargs})
        result = Mock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()
    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=mock_sandbox,
        ),
    ):
        await harbor_scorer()(mock_state, Mock(spec=Target))

    hook_call = next(call for call in exec_calls if call["cmd"][:2] == ["bash", "-c"])
    assert hook_call["kwargs"]["cwd"] == "/workspace/repo"


@pytest.mark.asyncio
async def test_harbor_scorer_skips_collect_on_invalid_config(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A harbor_config that fails validation skips the hooks instead of erroring."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")
    mock_state = _collect_state(
        tests_dir, test_script, {"verifier": {"collect": "not-a-list"}}
    )

    exec_calls: list[list[str]] = []

    async def track_exec(cmd: list[str], **_kwargs: object) -> Mock:
        exec_calls.append(cmd)
        result = Mock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()
    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=mock_sandbox,
        ),
        caplog.at_level(logging.WARNING, logger="inspect_harbor._harbor.scorer"),
    ):
        score = await harbor_scorer()(mock_state, Mock(spec=Target))

    assert score is not None
    assert score.value == 1.0
    assert not any(cmd[:2] == ["bash", "-c"] for cmd in exec_calls)
    assert RUN_TEST in exec_calls
    assert any("failed validation" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verifier_user,expected_user_kwarg",
    [
        (None, None),
        ("agent", "agent"),
    ],
)
async def test_harbor_scorer_passes_verifier_user(
    tmp_path: Path,
    verifier_user: str | None,
    expected_user_kwarg: str | None,
) -> None:
    """``[verifier].user`` from metadata flows to ``sandbox().exec(user=...)``."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    test_script = tests_dir / "test.sh"
    test_script.write_text("#!/bin/bash\necho 'test'", encoding="utf-8")

    mock_state = Mock(spec=TaskState)
    mock_state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(test_script),
        "verifier_timeout_sec": 60,
        "verifier_user": verifier_user,
    }
    mock_target = Mock(spec=Target)

    test_exec_kwargs: dict[str, Any] = {}

    async def track_exec(cmd: list[str], **kwargs: Any) -> Mock:
        if cmd in (RUN_TEST, RUN_TEST_AS_USER):
            test_exec_kwargs.update(kwargs)
        if cmd == CHMOD_TEST:
            assert kwargs.get("user") == "root"
            test_exec_kwargs["chmod_as_root"] = True
        result = Mock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()
    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=mock_sandbox,
        ):
            scorer = harbor_scorer()
            await scorer(mock_state, mock_target)

    assert test_exec_kwargs.get("user") == expected_user_kwarg


@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="runs the command with a real sh and bash",
)
@pytest.mark.parametrize(
    "lines,executable,expected",
    [
        pytest.param(
            [f"#!{sys.executable}", 'print("the shebang chose")'],
            True,
            "the shebang chose",
            id="shebang",
        ),
        pytest.param(
            ["# a comment", "#!/bin/bash", _BASH_ONLY],
            True,
            "bash",
            id="shebang-not-on-first-line",
        ),
        pytest.param([_BASH_ONLY], True, "bash", id="no-shebang"),
        pytest.param(["#!/bin/sh", _BASH_ONLY], False, "bash", id="not-executable"),
    ],
)
def test_run_command_picks_the_interpreter_harbor_would(
    tmp_path: Path, lines: list[str], executable: bool, expected: str
) -> None:
    """A script the kernel cannot exec runs under bash, as it does under Harbor."""
    script = tmp_path / "test.sh"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    script.chmod(0o755 if executable else 0o644)

    result = subprocess.run(
        ["sh", "-c", _run_command(str(script))],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.stdout.strip() == expected, result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="runs the command with a real sh")
def test_run_command_runs_under_sh_where_there_is_no_bash(tmp_path: Path) -> None:
    """An image without bash still runs a script that has no shebang."""
    script = tmp_path / "test.sh"
    script.write_text("echo ok\n", encoding="utf-8", newline="\n")
    script.chmod(0o755)
    sh = shutil.which("sh")
    assert sh is not None
    # A PATH that holds nothing: ``sh`` finds no bash, as in such an image.
    no_bash = tmp_path / "bin"
    no_bash.mkdir()

    result = subprocess.run(
        [sh, "-c", _run_command(str(script))],
        env={"PATH": str(no_bash)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert (result.returncode, result.stdout.strip()) == (0, "ok"), result.stderr


@pytest.mark.parametrize(
    "reward_txt,reward_json",
    [
        ("nan", None),
        (None, '{"reward": NaN}'),
        (None, '{"reward": "0.5"}'),
        (None, '{"reward": 1.0, "other": Infinity}'),
    ],
)
async def test_non_finite_rewards_are_rejected(
    reward_txt: str | None, reward_json: str | None
) -> None:
    """Like Harbor, NaN, infinite, and non-numeric rewards fail scoring loudly."""
    mock_sandbox = Mock()
    files = (
        {REWARD_TXT: reward_txt}
        if reward_txt is not None
        else {REWARD_JSON: reward_json}
    )
    mock_sandbox.read_file = AsyncMock(side_effect=_reader(files))  # type: ignore[arg-type]
    with patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox):
        with pytest.raises(VerifierOutputParseError, match="[Nn]on-"):
            await _parse_reward_file(exit_code=0)


# A dummy value, never a real credential.
HOST_KEY = "sk-dummy-judge-key-0123456789"
PLACEHOLDER = "[redacted: JUDGE_KEY]"
# A value that ``repr`` and JSON both spell differently from the value itself.
ESCAPED_KEY = 'sk-it\'s a "dummy"\\key-0123\x01456789'
JUDGE_ENV = {"JUDGE_KEY": "${HOST_JUDGE_KEY}"}
# The ``host_env_allow`` names a sample needs for ``JUDGE_ENV`` to read the host.
JUDGE_ALLOW = ["HOST_JUDGE_KEY"]
CLEANUP_CMDS = [
    ["rm", "-rf", "/tests"],
    ["rm", "-rf", "/logs/verifier"],
    ["rm", "-rf", "/logs/artifacts"],
]
# Prints the key on both streams, then whatever is left on standard input.
PRINT_KEY = (
    "printf 'out %s\\n' \"$JUDGE_KEY\"\n"
    "printf 'err %s\\n' \"$JUDGE_KEY\" >&2\n"
    "printf 'dir %s\\n' \"$TEST_DIR\"\n"
    "cat\n"
)


class _FakeSandbox(SandboxEnvironment):
    """A sandbox whose test script really runs, in a local shell.

    The scorer's own command line and standard input are executed as they
    are, with ``/tests/test.sh`` pointing at ``script``. The shell gets only
    the environment the scorer passed to ``exec``, so a variable the script
    sees was delivered by the scorer.
    """

    def __init__(
        self,
        tmp_path: Path,
        script: str = "",
        *,
        rewards: dict[str, str] | None = None,
        test_error: Exception | None = None,
        hang: bool = False,
        cleanup_error: Exception | None = None,
        cleanup_delay: float = 0,
        drop_input: bool = False,
    ) -> None:
        # Not ``super()``: a fake that is also a provider's class keeps that
        # class's constructor out of it.
        SandboxEnvironment.__init__(self)
        self.script_path = tmp_path / "grader.sh"
        # ``newline``: the shell reads the script, and not with ``\r\n`` lines.
        self.script_path.write_text(script, encoding="utf-8", newline="\n")
        self.rewards = {REWARD_TXT: "1.0"} if rewards is None else rewards
        self.test_error = test_error
        self.hang = hang
        self.cleanup_error = cleanup_error
        self.cleanup_delay = cleanup_delay
        self.removed: list[str] = []
        self.drop_input = drop_input
        self.cmds: list[list[str]] = []
        self.test_call: dict[str, Any] = {}
        self.raw: ExecResult[str] | None = None

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        # A checkpoint, as a real provider has: a cancelled caller stops here.
        await anyio.lowlevel.checkpoint()
        self.cmds.append(cmd)
        if cmd[0] == "rm" and self.cleanup_error is not None:
            raise self.cleanup_error
        if cmd[0] == "rm":
            await anyio.sleep(self.cleanup_delay)
            self.removed.append(cmd[-1])
        if cmd[:2] != ["sh", "-c"] or "/tests/test.sh" not in cmd[2]:
            return ExecResult(True, 0, "", "")

        self.test_call = {"cmd": cmd, "input": input, "env": env}
        if self.hang:
            await anyio.sleep_forever()
        if self.test_error is not None:
            raise self.test_error
        assert input is None or isinstance(input, str)
        done = subprocess.run(
            [
                "sh",
                "-c",
                cmd[2].replace("/tests/test.sh", self.script_path.as_posix()),
            ],
            input="" if self.drop_input else (input or ""),
            env={"PATH": os.environ["PATH"], **(env or {})},
            capture_output=True,
            text=True,
            check=False,
        )
        self.raw = ExecResult(
            done.returncode == 0, done.returncode, done.stdout, done.stderr
        )
        return self.raw

    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        pass

    async def read_file(  # type: ignore[override]
        self, file: str, text: bool = True, *, user: str | None = None
    ) -> str:
        if file in self.rewards:
            return self.rewards[file]
        raise FileNotFoundError(file)

    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: Any,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        pass


async def _score(
    tmp_path: Path,
    fake: _FakeSandbox,
    verifier_env: dict[str, str] | None = None,
    *,
    connection: str | None = None,
    sandboxes: int = 1,
    run_id: str = "run-1",
    host_env_allow: list[str] | None = None,
) -> Score | None:
    """Run the scorer against ``sandbox()`` as a sample sees it.

    The fake sandbox sits behind Inspect's event-recording wrapper and a fresh
    transcript, so ``transcript().events`` afterwards holds what an eval log
    would. The sample's own state is as Inspect keeps it: ``sandboxes``
    environments, and for the default one a stored connection of type
    ``connection`` (none when the provider gives no connection).
    ``host_env_allow`` is the sample's ``host_env_allow`` metadata: the host
    variables ``verifier_env`` may read (none when not given).
    """
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    state = Mock(spec=TaskState)
    state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(tests_dir / "test.sh"),
        "verifier_env": verifier_env or {},
    }
    if host_env_allow is not None:
        state.metadata["host_env_allow"] = host_env_allow
    proxy = SandboxEnvironmentProxy(fake)
    init_transcript(Transcript())
    with (
        _live_sample(fake, connection=connection, sandboxes=sandboxes, run_id=run_id),
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=proxy),
        patch("inspect_harbor._harbor.sandbox_utils.sandbox", return_value=proxy),
    ):
        return await harbor_scorer()(state, Mock(spec=Target))


@contextmanager
def _live_sample(
    default: SandboxEnvironment,
    *,
    connection: str | None = None,
    sandboxes: int = 1,
    run_id: str = "run-1",
) -> Iterator[None]:
    """Inspect's per-sample state: its sandboxes and their stored connections."""
    environments = {"default": default}
    environments.update({f"sidecar-{i}": default for i in range(1, sandboxes)})
    connections = (
        {"default": SandboxConnection(type=connection, command="")}
        if connection
        else {}
    )
    active: Any = SimpleNamespace(sandboxes=connections, run_id=run_id)
    tokens = (
        (sandbox_default_context_var, sandbox_default_context_var.set("default")),
        (
            sandbox_environments_context_var,
            sandbox_environments_context_var.set(environments),
        ),
        (_sample_active, _sample_active.set(active)),
    )
    try:
        yield
    finally:
        for var, token in tokens:
            var.reset(token)  # type: ignore[arg-type]


def _provider_fake(
    module: str, name: str, *, registered: str | None = None, docker: bool = False
) -> type[_FakeSandbox]:
    """A fake sandbox class that looks, from outside, like a provider's own.

    Args:
        module: The module the provider defines the class in.
        name: The class name.
        registered: The provider name the class is registered under, if any.
        docker: Whether the class is a subclass of Inspect's Docker sandbox.
    """
    bases = (_FakeSandbox, DockerSandboxEnvironment) if docker else (_FakeSandbox,)
    attrs: dict[str, Any] = {"__module__": module}
    if registered:
        attrs["__registry_info__"] = RegistryInfo(type="sandboxenv", name=registered)
    return type(name, bases, attrs)


_SANDBOXES = "inspect_sandboxes"
FAKE_DOCKER = _provider_fake("some_package.docker", "CustomDocker", docker=True)
FAKE_MODAL = _provider_fake(
    f"{_SANDBOXES}.modal._modal", "ModalSandboxEnvironment", registered="modal"
)
FAKE_DAYTONA = _provider_fake(
    f"{_SANDBOXES}.daytona._single_env", "DaytonaSingleServiceEnvironment"
)
FAKE_E2B = _provider_fake(
    f"{_SANDBOXES}.e2b._single_env", "E2BSingleServiceEnvironment"
)
FAKE_DAYTONA_DIND = _provider_fake(
    f"{_SANDBOXES}.daytona._dind_env", "DaytonaDinDServiceEnvironment"
)
FAKE_E2B_DIND = _provider_fake(
    f"{_SANDBOXES}.e2b._dind_env", "E2BDinDServiceEnvironment"
)
# Classes a provider might name differently one day.
FAKE_DAYTONA_RENAMED = _provider_fake(f"{_SANDBOXES}.daytona._env", "DaytonaService")
FAKE_OTHER = _provider_fake("some_package.k8s", "K8sSandbox", registered="k8s")
ALLOW_EXPOSED = "INSPECT_HARBOR_ALLOW_EXPOSED_VERIFIER_ENV"


@pytest.fixture(autouse=True)
def _fresh_run_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no once-per-run warning given."""
    monkeypatch.setattr("inspect_harbor._harbor.scorer._warned", set())
    monkeypatch.delenv(ALLOW_EXPOSED, raising=False)


@pytest.mark.parametrize(
    ("fake_class", "connection", "sandboxes", "route", "warning"),
    [
        pytest.param(FAKE_DOCKER, "docker", 1, "stdin", None, id="docker"),
        pytest.param(FAKE_DOCKER, "docker", 2, "stdin", None, id="docker-multi"),
        pytest.param(FAKE_MODAL, "modal", 1, "stdin", None, id="modal"),
        pytest.param(FAKE_DAYTONA, "daytona", 1, "env", None, id="daytona-single"),
        pytest.param(FAKE_E2B, "e2b", 1, "env", None, id="e2b-single"),
        # A single sandbox whose connection could not be stored.
        pytest.param(FAKE_E2B, None, 1, "env", None, id="e2b-single-no-connection"),
        pytest.param(FAKE_DAYTONA_DIND, None, 3, "refused", None, id="daytona-dind"),
        pytest.param(FAKE_E2B_DIND, None, 2, "refused", None, id="e2b-dind"),
        # The class alone says multi-service; so does the sandbox count alone.
        pytest.param(FAKE_E2B_DIND, None, 1, "refused", None, id="e2b-dind-by-class"),
        pytest.param(
            FAKE_DAYTONA_RENAMED, None, 2, "refused", None, id="daytona-dind-by-count"
        ),
        pytest.param(
            FAKE_DAYTONA_RENAMED, "daytona", 1, "env", None, id="daytona-renamed"
        ),
        pytest.param(
            _FakeSandbox, None, 1, "stdin", "of _FakeSandbox is not one", id="unknown"
        ),
        pytest.param(FAKE_OTHER, "k8s", 1, "stdin", "'k8s' is not one", id="other"),
    ],
)
async def test_host_verifier_key_route_follows_the_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fake_class: type[_FakeSandbox],
    connection: str | None,
    sandboxes: int,
    route: str,
    warning: str | None,
) -> None:
    """Standard input, exec environment or a refusal, by the live provider."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    fake = fake_class(tmp_path, PRINT_KEY)

    if route == "refused":
        with pytest.raises(VerifierExecError, match="was not run") as caught:
            await _score(
                tmp_path,
                fake,
                JUDGE_ENV,
                connection=connection,
                sandboxes=sandboxes,
                host_env_allow=JUDGE_ALLOW,
            )
        assert ALLOW_EXPOSED in str(caught.value)
        assert HOST_KEY not in str(caught.value)
        assert fake.test_call == {}
        assert fake.cmds[-3:] == CLEANUP_CMDS
        return

    score = await _score(
        tmp_path,
        fake,
        JUDGE_ENV,
        connection=connection,
        sandboxes=sandboxes,
        host_env_allow=JUDGE_ALLOW,
    )

    # The script saw the value, by the one route chosen.
    assert fake.raw is not None and fake.raw.stdout == f"out {HOST_KEY}\ndir /tests\n"
    if route == "stdin":
        assert HOST_KEY in fake.test_call["input"]
        assert fake.test_call["env"] == {"TEST_DIR": "/tests"}
    else:
        assert fake.test_call["input"] is None
        assert fake.test_call["env"] == {"TEST_DIR": "/tests", "JUDGE_KEY": HOST_KEY}
    assert not any(HOST_KEY in arg for arg in fake.test_call["cmd"])

    # Whatever the route, the value is in neither the score nor the events.
    assert score is not None and score.value == 1.0
    assert not any(HOST_KEY in s for s in _strings(score.model_dump(mode="json")))
    assert f"out {PLACEHOLDER}\n" in (score.explanation or "")
    assert not any(HOST_KEY in s for s in _recorded())
    assert not any(
        "test.sh" in (e.cmd or "")
        for e in transcript().events
        if isinstance(e, SandboxEvent)
    )
    (exec_record,) = _info_records("exec")
    assert exec_record["env"] == {"JUDGE_KEY": "[redacted]", "TEST_DIR": "[redacted]"}
    if warning is None:
        assert "[verifier].env" not in caplog.text
    else:
        assert warning in caplog.text


@pytest.mark.parametrize("fake_class", [FAKE_DAYTONA_DIND, FAKE_E2B_DIND])
async def test_multi_service_refusal_can_be_overridden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fake_class: type[_FakeSandbox],
) -> None:
    """With the opt-in set the value goes through the exec environment, once warned."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    monkeypatch.setenv(ALLOW_EXPOSED, "1")

    for sample in ("a", "b"):
        (tmp_path / sample).mkdir()
        fake = fake_class(tmp_path / sample, PRINT_KEY)
        score = await _score(
            tmp_path / sample, fake, JUDGE_ENV, sandboxes=2, host_env_allow=JUDGE_ALLOW
        )

        assert score is not None and score.value == 1.0
        assert fake.test_call["input"] is None
        assert fake.test_call["env"]["JUDGE_KEY"] == HOST_KEY
        assert not any(HOST_KEY in s for s in _recorded())

    assert caplog.text.count(f"{ALLOW_EXPOSED}=1") == 1
    assert HOST_KEY not in caplog.text


async def test_multi_service_sandbox_without_host_values_is_graded(
    tmp_path: Path,
) -> None:
    """The refusal is about host values: a task without them runs as ever."""
    fake = FAKE_DAYTONA_DIND(tmp_path, PRINT_KEY)

    score = await _score(tmp_path, fake, {"JUDGE_KEY": "literal-value"}, sandboxes=2)

    assert score is not None and score.value == 1.0
    assert fake.test_call["env"] == {"TEST_DIR": "/tests", "JUDGE_KEY": "literal-value"}


async def test_unknown_provider_warning_is_given_once_per_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Two samples of one run share a warning; another run gets its own."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)

    for sample, run_id in (("a", "run-1"), ("b", "run-1"), ("c", "run-2")):
        (tmp_path / sample).mkdir()
        fake = _FakeSandbox(tmp_path / sample, PRINT_KEY)
        await _score(
            tmp_path / sample,
            fake,
            JUDGE_ENV,
            run_id=run_id,
            host_env_allow=JUDGE_ALLOW,
        )

    assert caplog.text.count("is not one inspect_harbor knows") == 2


async def test_env_route_accepts_a_name_a_shell_would_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only standard input needs a shell name; the exec environment takes any."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    fake = FAKE_DAYTONA(tmp_path)

    score = await _score(
        tmp_path,
        fake,
        {"JUDGE-KEY": "${HOST_JUDGE_KEY}"},
        connection="daytona",
        host_env_allow=JUDGE_ALLOW,
    )

    assert score is not None and score.value == 1.0
    assert fake.test_call["env"]["JUDGE-KEY"] == HOST_KEY
    assert not any(HOST_KEY in s for s in _recorded())


async def test_env_route_exec_error_is_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An exec failure on the exec-environment route is scrubbed like any other."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    fake = FAKE_E2B(tmp_path, test_error=_ProviderError(f"exec failed: {HOST_KEY}"))

    with pytest.raises(VerifierExecError) as caught:
        await _score(
            tmp_path, fake, JUDGE_ENV, connection="e2b", host_env_allow=JUDGE_ALLOW
        )

    assert fake.test_call["env"]["JUDGE_KEY"] == HOST_KEY
    assert PLACEHOLDER in str(caught.value) and HOST_KEY not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not any(HOST_KEY in s for s in _recorded())


@pytest.mark.parametrize(
    ("fake_class", "connection", "expected"),
    [
        pytest.param(FAKE_MODAL, "modal", "modal", id="agree"),
        pytest.param(FAKE_MODAL, "docker", None, id="disagree"),
        pytest.param(FAKE_MODAL, None, "modal", id="class-only"),
        pytest.param(FAKE_DAYTONA, "daytona", "daytona", id="connection-only"),
        pytest.param(FAKE_DOCKER, None, "docker", id="subclass-of-registered"),
        pytest.param(_FakeSandbox, None, None, id="neither"),
    ],
)
def test_live_provider_name(
    tmp_path: Path,
    fake_class: type[_FakeSandbox],
    connection: str | None,
    expected: str | None,
) -> None:
    """The class's registered name and the stored connection must not disagree."""
    fake = fake_class(tmp_path)
    fake.connection = AsyncMock(side_effect=AssertionError("connection() called"))  # type: ignore[method-assign]

    with _live_sample(fake, connection=connection):
        assert live_provider_name(fake) == expected
        assert live_provider_name(SandboxEnvironmentProxy(fake)) == expected


def _strings(value: Any) -> list[str]:
    """Every string in a decoded JSON value, dict keys included."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for item in value.items() for part in item for s in _strings(part)]
    if isinstance(value, list):
        return [s for item in value for s in _strings(item)]
    return []


def _recorded() -> list[str]:
    """Every string the current transcript would write to an eval log."""
    return _strings([event.model_dump(mode="json") for event in transcript().events])


def _info_records(action: str) -> list[dict[str, Any]]:
    return [
        event.data
        for event in transcript().events
        if isinstance(event, InfoEvent)
        and isinstance(event.data, dict)
        and event.data.get("action") == action
    ]


@pytest.mark.parametrize(
    "key",
    [
        pytest.param(HOST_KEY, id="plain"),
        pytest.param('it\'s a "dummy"  key $HOME `id`\nsecond line\\', id="quoting"),
    ],
)
async def test_host_verifier_key_reaches_only_the_test_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """A host [verifier].env value is on stdin, not in argv, env, score or events."""
    monkeypatch.setenv("HOST_JUDGE_KEY", key)

    fake = _FakeSandbox(tmp_path, PRINT_KEY)
    score = await _score(tmp_path, fake, JUDGE_ENV, host_env_allow=JUDGE_ALLOW)

    # The script saw the exact value and an empty standard input.
    assert fake.raw is not None
    assert fake.raw.stdout == f"out {key}\ndir /tests\n"
    assert fake.raw.stderr == f"err {key}\n"
    # It was delivered on standard input only.
    assert fake.test_call["env"] == {"TEST_DIR": "/tests"}
    assert not any(key in arg for arg in fake.test_call["cmd"])

    assert score is not None and score.value == 1.0
    assert not any(key in s for s in _strings(score.model_dump(mode="json")))
    assert f"out {PLACEHOLDER}\n" in (score.explanation or "")
    assert f"err {PLACEHOLDER}\n" in (score.explanation or "")

    events = transcript().events
    assert not any(key in s for s in _recorded())
    # Other execs keep their sandbox events. The test script's exec and the
    # reward reads are each replaced by one record, inside the "verifier" span.
    sandbox_events = [e for e in events if isinstance(e, SandboxEvent)]
    sandbox_cmds = [e.cmd or "" for e in sandbox_events]
    assert "mkdir -p /logs/verifier" in sandbox_cmds
    assert "rm -rf /tests" in sandbox_cmds
    assert not any("test.sh" in cmd for cmd in sandbox_cmds)
    assert not any(e.action == "read_file" for e in sandbox_events)
    (exec_record,) = _info_records("exec")
    assert "/tests/test.sh" in exec_record["cmd"]
    assert exec_record["returncode"] == 0
    assert exec_record["env"] == {"JUDGE_KEY": "[redacted]", "TEST_DIR": "[redacted]"}
    assert f"out {PLACEHOLDER}" in exec_record["stdout"]
    assert f"err {PLACEHOLDER}" in exec_record["stderr"]
    assert _info_records("read_reward") == [
        {"action": "read_reward", "file": REWARD_TXT, "size": 3, "parsed": True}
    ]
    assert isinstance(events[0], SpanBeginEvent) and events[0].name == "verifier"
    assert isinstance(events[-1], SpanEndEvent)


@pytest.mark.parametrize(
    ("raw", "host_value", "printed", "on_stdin"),
    [
        pytest.param("${HOST_JUDGE_KEY}", "short-7", "short-7", True, id="under-8"),
        pytest.param(
            "a-fixed-long-value", None, "a-fixed-long-value", False, id="literal"
        ),
        pytest.param(
            "${HOST_JUDGE_KEY:-default-long-value}",
            None,
            "default-long-value",
            False,
            id="template-default",
        ),
    ],
)
async def test_short_and_task_written_values_are_not_scrubbed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
    host_value: str | None,
    printed: str,
    on_stdin: bool,
) -> None:
    """Only host values of 8+ characters are scrubbed; only host values use stdin."""
    monkeypatch.delenv("HOST_JUDGE_KEY", raising=False)
    if host_value is not None:
        monkeypatch.setenv("HOST_JUDGE_KEY", host_value)

    fake = _FakeSandbox(tmp_path, PRINT_KEY)
    score = await _score(tmp_path, fake, {"JUDGE_KEY": raw}, host_env_allow=JUDGE_ALLOW)

    assert score is not None
    assert f"out {printed}\n" in (score.explanation or "")
    assert any(f"out {printed}" in s for s in _recorded())
    assert ("JUDGE_KEY" not in fake.test_call["env"]) == on_stdin
    assert (fake.test_call["input"] is not None) == on_stdin


def test_scrub_replaces_longest_value_first() -> None:
    """A value that contains another is replaced whole, under its own name."""
    secrets = {"SHORT": "abcdefgh", "LONG": "abcdefgh-ijklmnop"}

    assert (
        _scrub("abcdefgh-ijklmnop and abcdefgh", secrets)
        == "[redacted: LONG] and [redacted: SHORT]"
    )


def test_resolve_env_vars_with_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a template that the host environment satisfied is a host value.

    Both variables are allowed.
    """
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    monkeypatch.delenv("HOST_UNSET", raising=False)

    resolved, from_host = resolve_env_vars_with_sources(
        {
            "A": "${HOST_JUDGE_KEY}",
            "B": "${HOST_UNSET:-fallback}",
            "C": "literal ${HOST_JUDGE_KEY}",
        },
        allow=frozenset({"HOST_JUDGE_KEY", "HOST_UNSET"}),
        table="[verifier].env",
    )

    assert resolved == {
        "A": HOST_KEY,
        "B": "fallback",
        "C": "literal ${HOST_JUDGE_KEY}",
    }
    assert from_host == {"A"}


@pytest.mark.parametrize(
    "cleanup_error", [None, _ProviderError("rm failed")], ids=["clean", "rm-fails"]
)
async def test_cleanup_runs_when_test_script_exec_raises(
    tmp_path: Path, cleanup_error: Exception | None
) -> None:
    """The scoring directories are removed, and a failed removal hides nothing."""
    fake = _FakeSandbox(
        tmp_path, test_error=RuntimeError("exec failed"), cleanup_error=cleanup_error
    )

    with pytest.raises(RuntimeError, match="exec failed"):
        await _score(tmp_path, fake)

    assert fake.cmds[-3:] == CLEANUP_CMDS
    # The failed run is still on record.
    (record,) = _info_records("exec")
    assert record["error"] == "RuntimeError"


async def test_cleanup_runs_when_scorer_is_cancelled(tmp_path: Path) -> None:
    """A scoring timeout cancels the test script but not the clean-up."""
    fake = _FakeSandbox(tmp_path, hang=True)

    with anyio.move_on_after(0.05) as scope:
        await _score(tmp_path, fake)

    assert scope.cancelled_caught
    assert fake.cmds[-3:] == CLEANUP_CMDS


async def test_cleanup_is_bounded_only_when_scoring_was_cancelled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A slow clean-up finishes after a normal run; after a cancelled one it is cut."""
    monkeypatch.setattr("inspect_harbor._harbor.scorer._CLEANUP_TIMEOUT_SEC", 0.05)

    (tmp_path / "finished").mkdir()
    (tmp_path / "cancelled").mkdir()
    finished = _FakeSandbox(tmp_path / "finished", cleanup_delay=0.1)
    score = await _score(tmp_path / "finished", finished)

    assert score is not None and score.value == 1.0
    assert finished.removed == ["/tests", "/logs/verifier", "/logs/artifacts"]
    assert "did not finish" not in caplog.text

    cancelled = _FakeSandbox(tmp_path / "cancelled", hang=True, cleanup_delay=0.1)
    with anyio.move_on_after(0.05) as scope:
        await _score(tmp_path / "cancelled", cancelled)

    assert scope.cancelled_caught
    assert cancelled.removed == []
    assert "Verifier clean-up did not finish" in caplog.text


async def test_failed_run_reports_its_error_when_cleanup_never_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandbox that stops answering cannot hide the test script's timeout."""
    monkeypatch.setattr("inspect_harbor._harbor.scorer._CLEANUP_TIMEOUT_SEC", 0.05)
    fake = _FakeSandbox(
        tmp_path,
        test_error=TimeoutError("Command timed out after 600 seconds"),
        cleanup_delay=math.inf,
    )

    with anyio.fail_after(5), pytest.raises(SandboxTimeoutError, match="600 seconds"):
        await _score(tmp_path, fake)

    assert fake.cmds[-1] == CLEANUP_CMDS[0] and fake.removed == []


async def test_cleanup_cancelled_part_way_still_removes_everything(
    tmp_path: Path,
) -> None:
    """A cancellation that arrives during the clean-up does not cut it short."""
    fake = _FakeSandbox(tmp_path, cleanup_delay=0.1)

    with anyio.move_on_after(0.15) as scope:
        await _score(tmp_path, fake)

    assert scope.cancelled_caught
    assert fake.removed[-3:] == ["/tests", "/logs/verifier", "/logs/artifacts"]


_TIMEOUT_MESSAGE = (
    f"Docker compose command 'exec --env JUDGE_KEY={HOST_KEY} default "
    "sh -c /tests/test.sh' timed out after 70 seconds"
)


@pytest.mark.parametrize(
    ("error", "raised"),
    [
        # Inspect's wrapper turns a provider's plain TimeoutError into its own.
        pytest.param(TimeoutError(_TIMEOUT_MESSAGE), SandboxTimeoutError, id="timeout"),
        pytest.param(
            SandboxTimeoutError(
                _TIMEOUT_MESSAGE, f"partial {HOST_KEY[:-2]}", reason="command"
            ),
            SandboxTimeoutError,
            id="classified-timeout",
        ),
        pytest.param(
            _ProviderError(f"exec failed: {HOST_KEY}"), VerifierExecError, id="other"
        ),
    ],
)
async def test_test_script_exec_error_is_scrubbed_and_unchained(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    raised: type[Exception],
) -> None:
    """An exec failure is re-raised without the key and without the original."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    fake = _FakeSandbox(tmp_path, test_error=error)

    with pytest.raises(Exception) as caught:
        await _score(tmp_path, fake, JUDGE_ENV, host_env_allow=JUDGE_ALLOW)

    assert type(caught.value) is raised
    assert HOST_KEY not in str(caught.value)
    assert PLACEHOLDER in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    if isinstance(caught.value, SandboxTimeoutError):
        # What Inspect's sample handling reads: the type and the reason.
        assert caught.value.reason == getattr(error, "reason", None)
        assert caught.value.truncated_output is None
    assert not any(HOST_KEY in s for s in _recorded())
    assert fake.cmds[-3:] == CLEANUP_CMDS


@pytest.mark.parametrize("host_value", [True, False], ids=["host-value", "none"])
async def test_host_values_need_sandbox_event_suppression(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    host_value: bool,
) -> None:
    """Without Inspect's event switch, a script with host values is not run."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    # An Inspect without the module that holds the switch.
    monkeypatch.setitem(sys.modules, "inspect_ai.util._sandbox.events", None)
    fake = _FakeSandbox(tmp_path, PRINT_KEY)

    if host_value:
        with pytest.raises(VerifierExecError, match="suppression is unavailable"):
            await _score(tmp_path, fake, JUDGE_ENV, host_env_allow=JUDGE_ALLOW)
        assert fake.test_call == {}
        assert not any(HOST_KEY in s for s in _recorded())
    else:
        score = await _score(tmp_path, fake)
        assert score is not None and score.value == 1.0
        assert "suppression is unavailable" in caplog.text
    assert fake.cmds[-3:] == CLEANUP_CMDS


async def test_docker_exec_timeout_does_not_log_the_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Through Inspect's Docker exec, with only the subprocess simulated.

    Every ``docker compose`` process times out, so the exec is retried and
    then fails. The key must be in none of the log records or the error.
    """
    docker = DockerSandboxEnvironment(
        "default",
        ComposeProject(
            name="inspect-harbor-test",
            config=None,
            sample_id=None,
            epoch=None,
            env=None,
        ),
        "/",
    )
    init_transcript(Transcript())

    with (
        patch(
            "inspect_ai.util._subprocess.open_process",
            AsyncMock(side_effect=TimeoutError()),
        ) as open_process,
        caplog.at_level(1, logger="inspect_ai"),
        pytest.raises(TimeoutError) as caught,
    ):
        await _run_test_script(
            SandboxEnvironmentProxy(docker),
            "/tests/test.sh",
            env_vars={"TEST_DIR": "/tests"},
            host_env={"JUDGE_KEY": HOST_KEY},
            user=None,
            timeout=5,
            secrets={"JUDGE_KEY": HOST_KEY},
        )

    logged = "\n".join(record.getMessage() for record in caplog.records)
    # The exec environment (TEST_DIR) shows the command line was captured.
    assert open_process.await_count == 3
    assert logged.count("Retrying docker compose command after timeout") == 2
    assert "TEST_DIR=/tests" in logged
    assert "TEST_DIR=/tests" in str(caught.value)
    assert HOST_KEY not in logged
    assert HOST_KEY not in str(caught.value)
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert not any(HOST_KEY in s for s in _recorded())


async def test_test_script_is_not_graded_without_its_host_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandbox that loses the exec's standard input is an error, not a score."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    fake = _FakeSandbox(tmp_path, PRINT_KEY, drop_input=True)

    with pytest.raises(VerifierExecError, match="was not run"):
        await _score(tmp_path, fake, JUDGE_ENV, host_env_allow=JUDGE_ALLOW)

    assert fake.raw is not None and fake.raw.stdout == ""


async def test_host_variable_needs_a_shell_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host value cannot be exported under a name a shell would reject."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    fake = _FakeSandbox(tmp_path, PRINT_KEY)

    with pytest.raises(ValueError, match="valid shell variable name"):
        await _score(
            tmp_path,
            fake,
            {"JUDGE-KEY; id": "${HOST_JUDGE_KEY}"},
            host_env_allow=JUDGE_ALLOW,
        )

    assert fake.test_call == {}


@pytest.mark.parametrize(
    ("path", "content"),
    [
        pytest.param(REWARD_JSON, f'{{"reward": {HOST_KEY}', id="json-malformed"),
        pytest.param(REWARD_JSON, json.dumps([HOST_KEY]), id="json-not-a-dict"),
        pytest.param(
            REWARD_JSON, json.dumps({"reward": HOST_KEY}), id="json-string-value"
        ),
        pytest.param(
            REWARD_JSON, json.dumps({HOST_KEY: "high"}), id="json-key-as-name"
        ),
        pytest.param(REWARD_TXT, f"not a number {HOST_KEY}", id="txt-malformed"),
        pytest.param(REWARD_TXT, "x" * 5000, id="txt-long"),
    ],
)
async def test_unparsable_reward_file_error_is_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, content: str
) -> None:
    """A reward file's content is not recorded, and errors quote little of it."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    fake = _FakeSandbox(tmp_path, rewards={path: content})

    with pytest.raises(VerifierOutputParseError) as caught:
        await _score(tmp_path, fake, JUDGE_ENV, host_env_allow=JUDGE_ALLOW)

    assert HOST_KEY not in str(caught.value)
    assert len(str(caught.value)) < 300
    # The parser's own exception holds the whole content: it is not chained.
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None or caught.value.__suppress_context__
    assert not any(HOST_KEY in s for s in _recorded())
    assert not any(
        e.action == "read_file"
        for e in transcript().events
        if isinstance(e, SandboxEvent)
    )
    assert _info_records("read_reward") == [
        {"action": "read_reward", "file": path, "size": len(content), "parsed": False}
    ]


@pytest.mark.parametrize(
    "reward",
    [
        pytest.param({"reward": ESCAPED_KEY}, id="value"),
        pytest.param({ESCAPED_KEY: "high"}, id="name"),
        pytest.param({"reward": [{ESCAPED_KEY: [ESCAPED_KEY]}]}, id="nested"),
        pytest.param([ESCAPED_KEY], id="not-a-dict"),
    ],
)
async def test_reward_json_error_scrubs_a_key_that_repr_would_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reward: Any
) -> None:
    """A key holding quotes, backslashes or control characters is still caught."""
    monkeypatch.setenv("HOST_JUDGE_KEY", ESCAPED_KEY)
    fake = _FakeSandbox(tmp_path, rewards={REWARD_JSON: json.dumps(reward)})

    with pytest.raises(VerifierOutputParseError) as caught:
        await _score(tmp_path, fake, JUDGE_ENV, host_env_allow=JUDGE_ALLOW)

    message = str(caught.value)
    assert PLACEHOLDER in message
    # Neither the key nor any escaped spelling of its distinctive parts.
    assert not any(part in message for part in ("sk-it", "dummy", "key-0123"))
    assert not any(ESCAPED_KEY in s for s in _recorded())


@pytest.mark.parametrize(
    ("reward", "value", "metadata"),
    [
        pytest.param(
            {"reward": 1.0, HOST_KEY: 0.5},
            1.0,
            {"reward": 1.0, PLACEHOLDER: 0.5},
            id="beside-reward",
        ),
        pytest.param(
            {f"judge-{HOST_KEY}": 0.75},
            0.75,
            {f"judge-{PLACEHOLDER}": 0.75},
            id="only-metric",
        ),
    ],
)
async def test_reward_json_metric_name_is_scrubbed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reward: dict[str, float],
    value: float,
    metadata: dict[str, float],
) -> None:
    """A key used as a metric name is stored as its placeholder; the score stands."""
    monkeypatch.setenv("HOST_JUDGE_KEY", HOST_KEY)
    fake = _FakeSandbox(tmp_path, rewards={REWARD_JSON: json.dumps(reward)})

    score = await _score(tmp_path, fake, JUDGE_ENV, host_env_allow=JUDGE_ALLOW)

    assert score is not None and score.value == value
    assert score.metadata == {"reward_dict": metadata}
    assert not any(HOST_KEY in s for s in _recorded())


async def test_reward_read_outside_a_sample_sandbox_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A sandbox that is not Inspect's wrapper is used as it is, with a warning."""
    mock_sandbox = Mock()
    mock_sandbox.read_file = AsyncMock(side_effect=_reader({REWARD_TXT: "1.0"}))

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=mock_sandbox),
        caplog.at_level(logging.WARNING, logger="inspect_harbor._harbor.scorer"),
    ):
        assert await _parse_reward_file(exit_code=0) == (1.0, None)

    assert "cannot be switched off" in caplog.text


class _TestsDirSandbox(_FakeSandbox):
    """A sandbox whose ``/tests`` is a real directory, ``tests_dir``.

    What the scorer uploads is written there, and its shell commands on
    ``/tests`` run on it. ``refusal`` is the result, or the error, of clearing
    ``/tests`` when that is not to work.
    """

    def __init__(
        self,
        tmp_path: Path,
        refusal: ExecResult[str] | Exception | None = None,
    ) -> None:
        super().__init__(tmp_path)
        self.tests_dir = tmp_path / "sandbox" / "tests"
        self.tests_dir.parent.mkdir()
        self.refusal = refusal
        self.cleared: list[tuple[str | None, str | None]] = []

    async def exec(
        self, cmd: list[str], *args: Any, user: str | None = None, **kwargs: Any
    ) -> ExecResult[str]:
        if cmd == CLEAR_TESTS:
            self.cleared.append((user, kwargs["cwd"]))
            if isinstance(self.refusal, Exception):
                raise self.refusal
            if self.refusal is not None:
                return self.refusal
        elif cmd[:2] != ["sh", "-c"] or "/tests/" not in cmd[2]:
            return await super().exec(cmd, *args, user=user, **kwargs)
        self.cmds.append(cmd)
        path = self.tests_dir.as_posix()
        done = subprocess.run(
            [part.replace("/tests", path) for part in cmd],
            input=kwargs.get("input") or "",
            env={"PATH": os.environ["PATH"], **(kwargs.get("env") or {})},
            capture_output=True,
            text=True,
            check=False,
        )
        return ExecResult(
            done.returncode == 0, done.returncode, done.stdout, done.stderr
        )

    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        assert isinstance(contents, bytes)
        target = Path(file.replace("/tests", self.tests_dir.as_posix(), 1))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents)


async def _score_tests_dir(
    tmp_path: Path, fake: _FakeSandbox, files: dict[str, str]
) -> Score | None:
    """Score a task whose ``tests/`` holds ``files`` and that reads a host value."""
    tests_dir = tmp_path / "task" / "tests"
    for name, text in files.items():
        path = tests_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    state = Mock(spec=TaskState)
    state.metadata = {
        "tests_dir": str(tests_dir),
        "test_path": str(tests_dir / "test.sh"),
        "verifier_env": {"JUDGE_KEY": "${TEST_JUDGE_KEY}"},
        "host_env_allow": ["TEST_JUDGE_KEY"],
    }
    proxy = SandboxEnvironmentProxy(fake)
    init_transcript(Transcript())
    with (
        _live_sample(fake, connection="docker", sandboxes=1, run_id="run-1"),
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=proxy),
        patch("inspect_harbor._harbor.sandbox_utils.sandbox", return_value=proxy),
    ):
        return await harbor_scorer()(state, Mock(spec=Target))


_LIST_TESTS = '#!/bin/sh\ncd "$(dirname "$0")" && ls -A\n'


@pytest.mark.skipif(sys.platform == "win32", reason="runs commands with a real sh")
@pytest.mark.parametrize(
    "left",
    ["nothing", "files", "file-at-tests", "link-at-tests", "link-at-test-sh"],
)
async def test_only_the_tasks_files_are_in_tests_when_the_script_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """What was at ``/tests`` before scoring is gone, and links are not followed."""
    monkeypatch.setenv("TEST_JUDGE_KEY", "judge-key-0123456789")
    fake = _TestsDirSandbox(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "kept").write_text("kept", encoding="utf-8")
    if left == "files":
        for name in ("test.sh", "conftest.py", ".hidden", "..odd", "sub/deep.py"):
            path = fake.tests_dir / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("left behind", encoding="utf-8")
    elif left == "file-at-tests":
        fake.tests_dir.write_text("left behind", encoding="utf-8")
    elif left == "link-at-tests":
        fake.tests_dir.symlink_to(outside, target_is_directory=True)
    elif left == "link-at-test-sh":
        fake.tests_dir.mkdir()
        (fake.tests_dir / "test.sh").symlink_to(outside / "kept")

    score = await _score_tests_dir(
        tmp_path, fake, {"test.sh": _LIST_TESTS, "data/case.txt": "case"}
    )

    assert score is not None and score.explanation is not None
    assert "stdout:\ndata\ntest.sh\n" in score.explanation
    assert [path.name for path in outside.iterdir()] == ["kept"]
    assert (outside / "kept").read_text(encoding="utf-8") == "kept"
    assert fake.cleared == [(None, "/")]


@pytest.mark.parametrize(
    "files",
    [{"Dockerfile": "FROM scratch"}, {"test.sh/README": "a directory"}],
    ids=["missing", "directory"],
)
async def test_nothing_runs_when_the_task_has_no_test_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]
) -> None:
    """A script already at ``/tests/test.sh`` is not run in place of the task's."""
    monkeypatch.setenv("TEST_JUDGE_KEY", "judge-key-0123456789")
    fake = _TestsDirSandbox(tmp_path)
    fake.tests_dir.mkdir()
    ran = tmp_path / "ran"
    (fake.tests_dir / "test.sh").write_text(
        f"#!/bin/sh\ntouch '{ran.as_posix()}'\n", encoding="utf-8", newline="\n"
    )

    with (
        patch("inspect_harbor._harbor.scorer.resolve_env_vars_with_sources") as resolve,
        pytest.raises(CopyTestsDirError, match="Test script not found"),
    ):
        await _score_tests_dir(tmp_path, fake, files)

    assert fake.cmds == CLEANUP_CMDS
    assert not ran.exists()
    resolve.assert_not_called()


@pytest.mark.parametrize(
    ("refusal", "error"),
    [
        (ExecResult(False, 1, "", "rm: Permission denied"), CopyTestsDirError),
        (TimeoutError("slow"), CopyTestsDirError),
        (LimitExceededError("time", value=1, limit=1), LimitExceededError),
        (SandboxUnavailableError("gone"), SandboxUnavailableError),
    ],
    ids=["denied", "timeout", "limit", "unavailable"],
)
async def test_tests_are_not_run_unless_the_directory_was_cleared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusal: ExecResult[str] | Exception,
    error: type[Exception],
) -> None:
    """Scoring stops, and root is not asked to clear what the agent left."""
    monkeypatch.setenv("TEST_JUDGE_KEY", "judge-key-0123456789")
    fake = _TestsDirSandbox(tmp_path, refusal)
    fake.tests_dir.mkdir()

    with pytest.raises(error):
        await _score_tests_dir(tmp_path, fake, {"test.sh": _LIST_TESTS})

    assert fake.cleared == [(None, "/")]
    assert fake.cmds == CLEANUP_CMDS
    assert not (fake.tests_dir / "test.sh").exists()

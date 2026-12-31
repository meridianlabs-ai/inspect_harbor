"""Tests for Harbor solver."""

import logging
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest
from inspect_ai.model import ModelName
from inspect_ai.solver import TaskState
from inspect_harbor._harbor.sandbox_utils import (
    copy_directory_to_sandbox,
)
from inspect_harbor._harbor.solver import oracle


@pytest.mark.asyncio
async def test_oracle_executes_solution_script():
    """Test that oracle solver executes the solve.sh script."""
    state = TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="test input",
        messages=[],
        metadata={
            "solution_dir": "/fake/solution",
            "solve_path": "/fake/solution/solve.sh",
        },
    )

    mock_sandbox = Mock()
    exec_calls: list[list[str]] = []

    async def track_exec(cmd: list[str], **_kwargs: object) -> Mock:
        exec_calls.append(cmd)
        return Mock(returncode=0, stdout="", stderr="")

    mock_sandbox.exec = AsyncMock(side_effect=track_exec)
    mock_sandbox.write_file = AsyncMock()

    with (
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ),
        patch("inspect_harbor._harbor.solver.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.solver.copy_directory_to_sandbox",
            new_callable=AsyncMock,
        ) as mock_copy,
        patch("pathlib.Path.exists", return_value=True),
    ):
        solver_fn = oracle()
        result_state = await solver_fn(state, Mock())

        mock_copy.assert_called_once_with(Path("/fake/solution"), "/solution")

        assert len(exec_calls) == 1
        assert exec_calls[0] == ["bash", "-l", "/solution/solve.sh"]

        assert result_state == state


@pytest.mark.asyncio
async def test_oracle_with_environment_variables():
    """Test that oracle passes environment variables to the solution."""
    state = TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="test input",
        messages=[],
        metadata={
            "solution_dir": "/fake/solution",
            "solve_path": "/fake/solution/solve.sh",
            "solution_env": {"API_KEY": "test123", "DEBUG": "true"},
        },
    )

    mock_sandbox = Mock()
    mock_sandbox.exec = AsyncMock(return_value=Mock(returncode=0, stdout="", stderr=""))

    with (
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ),
        patch("inspect_harbor._harbor.solver.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.solver.copy_directory_to_sandbox",
            new_callable=AsyncMock,
        ),
        patch("pathlib.Path.exists", return_value=True),
    ):
        solver_fn = oracle()
        await solver_fn(state, Mock())

        # The solution script is the only exec.
        calls = mock_sandbox.exec.call_args_list
        assert len(calls) == 1

        # Check solution execution call
        first_call_args = calls[0]
        assert first_call_args[1]["env"] == {"API_KEY": "test123", "DEBUG": "true"}


@pytest.mark.asyncio
async def test_oracle_resolves_env_var_templates(monkeypatch: pytest.MonkeyPatch):
    """Test that oracle resolves an allowed environment variable template (${VAR})."""
    # Set up test environment variable
    monkeypatch.setenv("TEST_SOLVER_API_KEY", "sk-test-oracle-456")

    state = TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="test input",
        messages=[],
        metadata={
            "solution_dir": "/fake/solution",
            "solve_path": "/fake/solution/solve.sh",
            "solution_env": {
                "OPENAI_API_KEY": "${TEST_SOLVER_API_KEY}",
                "MODEL_NAME": "gpt-4o",
                "DEBUG": "true",
            },
            "host_env_allow": ["TEST_SOLVER_API_KEY"],
        },
    )

    mock_sandbox = Mock()
    mock_sandbox.exec = AsyncMock(return_value=Mock(returncode=0, stdout="", stderr=""))

    with (
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ),
        patch("inspect_harbor._harbor.solver.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.solver.copy_directory_to_sandbox",
            new_callable=AsyncMock,
        ),
        patch("pathlib.Path.exists", return_value=True),
    ):
        solver_fn = oracle()
        await solver_fn(state, Mock())

        # The solution script is the only exec.
        calls = mock_sandbox.exec.call_args_list
        assert len(calls) == 1

        # Check solution execution call - verify template was resolved
        first_call_args = calls[0]
        assert (
            first_call_args[1]["env"]
            == {
                "OPENAI_API_KEY": "sk-test-oracle-456",  # Resolved from ${TEST_SOLVER_API_KEY}
                "MODEL_NAME": "gpt-4o",
                "DEBUG": "true",
            }
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "returncode,expected_warnings",
    [
        (0, []),
        (3, ["The oracle's solution script exited with code 3"]),
        (None, ["The oracle's solution script exited with code None"]),
    ],
    ids=["zero", "non-zero", "no-code"],
)
async def test_oracle_warns_when_the_solution_script_fails(
    returncode: int | None,
    expected_warnings: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed solution script is warned about, and the solver returns the state."""
    state = TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="test input",
        messages=[],
        metadata={
            "solution_dir": "/fake/solution",
            "solve_path": "/fake/solution/solve.sh",
        },
    )

    mock_sandbox = Mock()
    mock_sandbox.exec = AsyncMock(
        return_value=Mock(
            returncode=returncode, stdout="error output", stderr="error details"
        )
    )

    with (
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ),
        patch("inspect_harbor._harbor.solver.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.solver.copy_directory_to_sandbox",
            new_callable=AsyncMock,
        ),
        patch("pathlib.Path.exists", return_value=True),
        caplog.at_level(logging.WARNING, logger="inspect_harbor._harbor.solver"),
    ):
        solver_fn = oracle()
        result_state = await solver_fn(state, Mock())

    assert result_state == state
    assert [record.getMessage() for record in caplog.records] == expected_warnings


@pytest.mark.asyncio
async def test_oracle_with_relative_solve_path():
    """Test that oracle correctly handles relative solve paths."""
    state = TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="test input",
        messages=[],
        metadata={
            "solution_dir": "/fake/solution",
            "solve_path": "/fake/solution/scripts/solve.sh",
            "harbor_config": {"agent": {"timeout_sec": 300}},
        },
    )

    mock_sandbox = Mock()
    exec_calls: list[list[str]] = []

    async def track_exec(cmd: list[str], **_kwargs: object) -> Mock:
        exec_calls.append(cmd)
        return Mock(returncode=0, stdout="", stderr="")

    mock_sandbox.exec = AsyncMock(side_effect=track_exec)

    with (
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ),
        patch("inspect_harbor._harbor.solver.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.solver.copy_directory_to_sandbox",
            new_callable=AsyncMock,
        ),
        patch("pathlib.Path.exists", return_value=True),
    ):
        solver_fn = oracle()
        await solver_fn(state, Mock())

        assert len(exec_calls) == 1
        assert exec_calls[0] == ["bash", "-l", "/solution/scripts/solve.sh"]


@pytest.mark.asyncio
async def test_copy_directory_to_sandbox():
    """Test helper function that copies directory to sandbox."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)

        (tmp_path / "file1.txt").write_text("content1", encoding="utf-8")
        (tmp_path / "subdir").mkdir()
        (tmp_path / "subdir" / "file2.txt").write_text("content2", encoding="utf-8")

        mock_sandbox = Mock()
        mock_sandbox.write_file = AsyncMock()

        with patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ):
            await copy_directory_to_sandbox(str(tmp_path), "/test")

            assert mock_sandbox.write_file.call_count == 2
            calls = [call[0] for call in mock_sandbox.write_file.call_args_list]
            paths_and_contents = {call[0]: call[1] for call in calls}

            # All files copied as bytes
            assert "/test/file1.txt" in paths_and_contents
            assert paths_and_contents["/test/file1.txt"] == b"content1"
            assert isinstance(paths_and_contents["/test/file1.txt"], bytes)

            assert "/test/subdir/file2.txt" in paths_and_contents
            assert paths_and_contents["/test/subdir/file2.txt"] == b"content2"
            assert isinstance(paths_and_contents["/test/subdir/file2.txt"], bytes)


@pytest.mark.asyncio
async def test_copy_directory_with_binary_files_to_sandbox():
    """Test copying directory with text and binary files to sandbox."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)

        # Create text and binary files
        script_content = b"#!/bin/bash\necho test"
        (tmp_path / "script.sh").write_bytes(script_content)
        binary_data = b"\x00\x01\x02\x03\xff\xfe\xfd"
        (tmp_path / "data.bin").write_bytes(binary_data)

        mock_sandbox = Mock()
        mock_sandbox.write_file = AsyncMock()

        with patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ):
            await copy_directory_to_sandbox(str(tmp_path), "/solution")

            assert mock_sandbox.write_file.call_count == 2
            calls = [call[0] for call in mock_sandbox.write_file.call_args_list]
            paths_and_contents = {call[0]: call[1] for call in calls}

            # All files copied as bytes
            assert "/solution/script.sh" in paths_and_contents
            assert paths_and_contents["/solution/script.sh"] == script_content
            assert isinstance(paths_and_contents["/solution/script.sh"], bytes)

            assert "/solution/data.bin" in paths_and_contents
            assert paths_and_contents["/solution/data.bin"] == binary_data
            assert isinstance(paths_and_contents["/solution/data.bin"], bytes)


@pytest.mark.asyncio
async def test_oracle_missing_solution_dir_metadata():
    """Test oracle raises error when solution_dir metadata is missing."""
    from inspect_harbor._harbor.solver import CopySolutionDirError, oracle

    state = TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="test input",
        messages=[],
        metadata={},  # Missing solution_dir
    )

    solver_fn = oracle()

    with pytest.raises(
        CopySolutionDirError, match="solution_dir not found in metadata"
    ):
        await solver_fn(state, Mock())


@pytest.mark.asyncio
async def test_oracle_missing_solve_path_metadata():
    """Test oracle raises error when solve_path metadata is missing."""
    from inspect_harbor._harbor.solver import CopySolutionDirError, oracle

    state = TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="test input",
        messages=[],
        metadata={"solution_dir": "/fake/solution"},  # Missing solve_path
    )

    solver_fn = oracle()

    with pytest.raises(CopySolutionDirError, match="solve_path not found in metadata"):
        await solver_fn(state, Mock())


@pytest.mark.asyncio
async def test_oracle_solution_directory_not_found():
    """Test oracle raises error when solution directory doesn't exist."""
    from inspect_harbor._harbor.solver import CopySolutionDirError, oracle

    state = TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="test input",
        messages=[],
        metadata={
            "solution_dir": "/nonexistent/solution",
            "solve_path": "/nonexistent/solution/solve.sh",
        },
    )

    solver_fn = oracle()

    with pytest.raises(CopySolutionDirError, match="Solution directory not found"):
        await solver_fn(state, Mock())


@pytest.mark.asyncio
async def test_oracle_solve_path_not_relative_to_solution_dir():
    """Test oracle raises error when solve_path is not relative to solution_dir."""
    from inspect_harbor._harbor.solver import CopySolutionDirError, oracle

    state = TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="test input",
        messages=[],
        metadata={
            "solution_dir": "/fake/solution",
            "solve_path": "/completely/different/path/solve.sh",  # Not relative
        },
    )

    mock_sandbox = Mock()
    mock_sandbox.write_file = AsyncMock()

    with (
        patch("inspect_harbor._harbor.solver.sandbox", return_value=mock_sandbox),
        patch("pathlib.Path.exists", return_value=True),
        pytest.raises(
            CopySolutionDirError,
            match="Solve path .* is not relative to solution directory",
        ),
    ):
        solver_fn = oracle()
        await solver_fn(state, Mock())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agent_user,expected_user_kwarg",
    [
        (None, None),
        ("agent", "agent"),
    ],
    ids=["no-user", "explicit-user"],
)
async def test_oracle_passes_agent_user(
    agent_user: str | None, expected_user_kwarg: str | None
) -> None:
    """``[agent].user`` from metadata flows to ``sandbox().exec(user=...)``."""
    state = TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="x",
        messages=[],
        metadata={
            "solution_dir": "/fake/solution",
            "solve_path": "/fake/solution/solve.sh",
            "agent_user": agent_user,
        },
    )

    captured_kwargs: dict[str, object] = {}

    async def track_exec(cmd: list[str], **kwargs: object) -> Mock:
        if cmd[:2] == ["bash", "-l"]:
            captured_kwargs.update(kwargs)
        return Mock(returncode=0, stdout="", stderr="")

    mock_sandbox = Mock()
    mock_sandbox.exec = AsyncMock(side_effect=track_exec)

    with (
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=mock_sandbox
        ),
        patch("inspect_harbor._harbor.solver.sandbox", return_value=mock_sandbox),
        patch(
            "inspect_harbor._harbor.solver.copy_directory_to_sandbox",
            new_callable=AsyncMock,
        ),
        patch("pathlib.Path.exists", return_value=True),
    ):
        await oracle()(state, Mock())

    assert captured_kwargs.get("user") == expected_user_kwarg

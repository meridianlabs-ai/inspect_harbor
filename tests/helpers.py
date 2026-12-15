"""Shared helpers for tests: task directories and sandboxes that really run."""

import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import override

import anyio
import anyio.lowlevel
import anyio.to_thread
import pytest
from inspect_ai.util import (
    ComposeConfig,
    ExecResult,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxUserUnsupportedError,
    sandboxenv,
)

FAKE_PROVIDER = "harbor_fake"

# For a test that uses ``RootedSandbox``, which runs the commands a sandbox
# is given (``sh``, ``tar``) on the test host.
NEEDS_POSIX_HOST = pytest.mark.skipif(
    sys.platform == "win32", reason="runs a sandbox's shell commands on the host"
)

# A test script for ``RootedSandbox``: paths go through ``$SANDBOX_ROOT``.
PASS_IF_ANSWER_IS_42 = """\
#!/bin/sh
if [ "$(cat "$SANDBOX_ROOT/app/answer.txt" 2>/dev/null)" = 42 ]; then
  echo 1 > "$SANDBOX_ROOT/logs/verifier/reward.txt"
else
  echo 0 > "$SANDBOX_ROOT/logs/verifier/reward.txt"
fi
"""


def make_task(
    root: Path,
    toml: str = "",
    instruction: str | None = "Do the thing.",
    with_test: bool = True,
    test_name: str = "test.sh",
    dirname: str = "my-task",
) -> Path:
    """Write a minimal task directory under ``root`` and return it."""
    task_dir = root / dirname
    (task_dir / "environment").mkdir(parents=True)
    (task_dir / "environment" / "Dockerfile").write_text(
        "FROM scratch\n", encoding="utf-8"
    )
    (task_dir / "task.toml").write_text(toml, encoding="utf-8")
    if instruction is not None:
        (task_dir / "instruction.md").write_text(instruction, encoding="utf-8")
    if with_test:
        (task_dir / "tests").mkdir()
        (task_dir / "tests" / test_name).write_text("#!/bin/bash\n", encoding="utf-8")
    return task_dir


class RootedSandbox(SandboxEnvironment):
    """A sandbox whose filesystem is a host directory and whose commands really run.

    Absolute paths passed as command arguments, and ``/tests`` and ``/logs``
    paths written inside a shell script, are mapped below ``root``, so the
    product's own ``tar`` and shell commands run unchanged. Every command
    gets ``SANDBOX_ROOT`` in its environment, for test scripts that need to
    name a path themselves. ``id`` reports ``ids`` and ``chown`` only records
    its arguments (in ``chowns``), so tests do not depend on who runs them.

    Attributes:
        root: The directory that stands for ``/``.
        calls: Every ``exec`` as ``(cmd, user)``.
        exec_io: Every ``exec`` as ``(cmd, input, env)``.
        exec_cwds: The ``cwd`` of every ``exec``.
        exec_timeouts: The ``timeout`` of every ``exec``.
        writes: Every ``write_file`` as ``(file, user)``.
        reads: Every ``read_file`` as ``(file, user)``.
        on_exec: Called with each command before it runs. A returned
            ``ExecResult`` is the command's result, a returned exception is
            raised, and ``None`` lets the command run.
        write_error: Raised by ``write_file`` when set.
        root_error: Raised by ``exec`` as root when set, as in a sandbox that
            cannot switch user.
        file_users: Whether ``write_file`` and ``read_file`` accept a named
            user; when not, they raise ``SandboxUserUnsupportedError`` for
            one.
        container_env: Environment every command starts with, as a
            container's own environment is.
        user_keeps_env: Whether a command run as a named user still starts
            with ``container_env``. A provider that switches user with
            ``sudo`` passes on only the variables given to that call.
        workdir: The directory a command without ``cwd`` reports it is in.
        start_dir: The directory a command without ``cwd`` is started in,
            when it is to be one that may be missing. As on a container
            runtime, no such command can start while it is.
    """

    file_users: bool = True
    user_keeps_env: bool = True
    workdir: str = "/"
    start_dir: str | None = None

    def __init__(self, root: Path, ids: tuple[str, str] = ("1000", "1000")) -> None:
        super().__init__()
        self.root = root
        self.ids = ids
        self.calls: list[tuple[list[str], str | None]] = []
        self.writes: list[tuple[str, str | None]] = []
        self.reads: list[tuple[str, str | None]] = []
        self.exec_io: list[tuple[list[str], str | bytes | None, dict[str, str]]] = []
        self.exec_timeouts: list[int | None] = []
        self.exec_cwds: list[str | None] = []
        self.on_exec: Callable[[list[str]], ExecResult[str] | Exception | None] = (
            lambda cmd: None
        )
        self.write_error: Exception | None = None
        self.root_error: Exception | None = None
        self.container_env: dict[str, str] = {}
        (root / "tmp").mkdir(parents=True, exist_ok=True)
        self._shims = root.parent / f"{root.name}-shims"
        self._shims.mkdir(exist_ok=True)
        self.shim("chown", f'#!/bin/sh\necho "$@" >> {self._shims}/chown.log\n')

    @property
    def chowns(self) -> list[str]:
        """Arguments of every ``chown`` run in this sandbox."""
        log = self._shims / "chown.log"
        return log.read_text(encoding="utf-8").splitlines() if log.exists() else []

    def shim(self, name: str, script: str) -> None:
        """Put a program called ``name`` ahead of the host's for every command."""
        program = self._shims / name
        program.write_text(script, encoding="utf-8")
        program.chmod(0o755)

    def path(self, container_path: str) -> Path:
        """The host path that stands for ``container_path``."""
        return self.root / container_path.lstrip("/")

    @override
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
        self.calls.append((cmd, user))
        self.exec_io.append((cmd, input, dict(env or {})))
        self.exec_timeouts.append(timeout)
        self.exec_cwds.append(cwd)
        if user == "root" and self.root_error is not None:
            raise self.root_error
        outcome = self.on_exec(cmd)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            return outcome
        if cwd is None and self.start_dir and not self.path(self.start_dir).is_dir():
            return ExecResult(
                False, 127, "", f'chdir to cwd ("{self.start_dir}") failed'
            )
        if cmd == ["sh", "-c", "pwd"]:
            return ExecResult(True, 0, f"{self.workdir}\n", "")
        if cmd == ["sh", "-c", "id -u && id -g"]:
            return ExecResult(True, 0, "\n".join(self.ids) + "\n", "")

        if cmd[0] in ("sh", "/bin/sh") and cmd[1] == "-c":
            mapped = ["sh", "-c", self._map_script(cmd[2]), *map(self._map, cmd[3:])]
        else:
            mapped = [cmd[0], *map(self._map, cmd[1:])]
        done = await anyio.to_thread.run_sync(
            lambda: subprocess.run(
                mapped,
                input=input.encode() if isinstance(input, str) else input,
                cwd=self._map(cwd) if cwd else self.root,
                env={
                    "PATH": f"{self._shims}:{os.environ['PATH']}",
                    "SANDBOX_ROOT": str(self.root),
                    **(
                        self.container_env
                        if user is None or self.user_keeps_env
                        else {}
                    ),
                    **(env or {}),
                },
                capture_output=True,
                check=False,
            )
        )
        return ExecResult(
            done.returncode == 0,
            done.returncode,
            done.stdout.decode(errors="replace"),
            done.stderr.decode(errors="replace"),
        )

    @override
    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        await anyio.lowlevel.checkpoint()
        if self.write_error is not None:
            raise self.write_error
        if user is not None and not self.file_users:
            raise SandboxUserUnsupportedError(f"cannot write files as {user!r}")
        self.writes.append((file, user))
        target = self.path(file)
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(contents, str):
            target.write_text(contents, encoding="utf-8")
        else:
            target.write_bytes(contents)

    @override
    async def read_file(  # type: ignore[override]
        self, file: str, text: bool = True, *, user: str | None = None
    ) -> str | bytes:
        await anyio.lowlevel.checkpoint()
        if user is not None and not self.file_users:
            raise SandboxUserUnsupportedError(f"cannot read files as {user!r}")
        self.reads.append((file, user))
        target = self.path(file)
        if not target.is_file():
            raise FileNotFoundError(file)
        return target.read_text(encoding="utf-8") if text else target.read_bytes()

    @classmethod
    @override
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        pass

    def _map(self, arg: str) -> str:
        if arg == "/":
            return str(self.root)
        if arg.startswith("/") and not arg.startswith(str(self.root.parent)):
            return f"{self.root}{arg}"
        return arg

    def _map_script(self, script: str) -> str:
        return re.sub(
            r"(?:(?<=[\s;(])|^)/(?=(?:tests|logs)\b)", f"{self.root}/", script
        )


@sandboxenv(name=FAKE_PROVIDER)
class FakeProvider(RootedSandbox):
    """A registered sandbox provider that starts ``RootedSandbox`` environments.

    State is kept on the class, as a provider's is; ``reset`` gives a test a
    clean one. A sandbox started with a task name beginning ``verifier-`` is
    a separate verifier's.

    Attributes:
        base: Directory the sandboxes' roots are created in.
        ids: What ``id`` reports in sandboxes started from now on.
        verifier_class: Class of the sandboxes started for verifiers, when
            they are to look like another provider's.
        builds: Config of every ``task_init`` call.
        build_names: Task name of every ``task_init`` call.
        started: Every sandbox ``sample_init`` returned, with its task name
            and config.
        cleaned: Every sandbox ``sample_cleanup`` was called for.
        build_error: Raised by ``task_init`` when set.
        build_delay: Seconds ``task_init`` takes.
        start_error: Raised by ``sample_init`` for a verifier when set.
        start_delay: Seconds ``sample_init`` takes for a verifier.
    """

    base: Path
    default_ids: tuple[str, str] = ("1000", "1000")
    verifier_class: "type[FakeProvider] | None" = None
    builds: list[ComposeConfig] = []
    build_names: list[str] = []
    started: list[tuple[str, ComposeConfig, "FakeProvider"]] = []
    cleaned: list[SandboxEnvironment] = []
    build_error: Exception | None = None
    build_delay: float = 0
    start_error: Exception | None = None
    start_delay: float = 0

    @classmethod
    def reset(cls, base: Path) -> None:
        """Forget everything and create sandboxes below ``base`` from now on."""
        cls.base = base
        cls.default_ids = ("1000", "1000")
        cls.file_users = True
        cls.user_keeps_env = True
        cls.workdir = "/"
        cls.verifier_class = None
        cls.builds = []
        cls.build_names = []
        cls.started = []
        cls.cleaned = []
        cls.build_error = None
        cls.build_delay = 0
        cls.start_error = None
        cls.start_delay = 0

    @classmethod
    def verifiers(cls) -> list["FakeProvider"]:
        """The sandboxes started for separate verifiers, in order."""
        return [env for name, _, env in cls.started if name.startswith("verifier-")]

    @classmethod
    def agents(cls) -> list["FakeProvider"]:
        """The sandboxes started for samples, in order."""
        return [env for name, _, env in cls.started if not name.startswith("verifier-")]

    @classmethod
    @override
    def config_files(cls) -> list[str]:
        # Marks the provider docker compatible, so Inspect hands it the
        # sample's ComposeConfig.
        return ["compose.yaml"]

    @classmethod
    @override
    async def task_init(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None
    ) -> None:
        assert isinstance(config, ComposeConfig)
        cls.builds.append(config)
        cls.build_names.append(task_name)
        await anyio.sleep(cls.build_delay)
        if cls.build_error is not None:
            raise cls.build_error

    @classmethod
    @override
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        assert isinstance(config, ComposeConfig)
        if task_name.startswith("verifier-"):
            await anyio.sleep(cls.start_delay)
            if cls.start_error is not None:
                raise cls.start_error
        made = cls
        if task_name.startswith("verifier-") and cls.verifier_class is not None:
            made = cls.verifier_class
        env = made(cls.base / f"sandbox-{len(cls.started)}", cls.default_ids)
        # The verifier's one service is ``default``; the agent's is whichever
        # service the converter flagged.
        service = config.services.get("default") or next(
            (s for s in config.services.values() if s.x_default),
            next(iter(config.services.values())),
        )
        service_env = service.environment
        if isinstance(service_env, dict):
            env.container_env = {k: str(v) for k, v in service_env.items()}
        elif service_env:
            env.container_env = dict(item.split("=", 1) for item in service_env)
        cls.started.append((task_name, config, env))
        return {"default": env}

    @classmethod
    @override
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        # A checkpoint, as a real provider has: a cancelled caller stops here.
        await anyio.lowlevel.checkpoint()
        cls.cleaned.extend(environments.values())


def make_separate_task(
    root: Path,
    *,
    toml: str = "",
    test_sh: str | None = None,
    dirname: str = "separate-task",
) -> Path:
    """Write a separate-mode task whose verifier uses the agent's image (case C).

    The default test script passes when the artifact ``/app/answer.txt`` it
    was given holds ``42``.
    """
    task_dir = make_task(
        root,
        toml='artifacts = ["/app"]\n[verifier]\nenvironment_mode = "separate"\n' + toml,
        dirname=dirname,
    )
    (task_dir / "tests" / "test.sh").write_text(
        test_sh if test_sh is not None else PASS_IF_ANSWER_IS_42,
        encoding="utf-8",
    )
    return task_dir

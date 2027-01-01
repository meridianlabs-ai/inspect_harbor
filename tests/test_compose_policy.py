"""Tests for what a task's compose file may ask of the machine it runs on."""

import itertools
import os
import shutil
import sys
from pathlib import Path

import pytest
import yaml
from inspect_ai.util import ComposeBuild
from inspect_harbor._harbor import compose_policy, converters
from inspect_harbor._harbor.compose_policy import (
    COMPOSE_GRANTS,
    build_path_on_this_host,
    compose_refusals,
    is_docker_host_path,
    is_drive_path,
    parse_compose_allow,
)
from inspect_harbor._harbor.converters import harbor_to_compose_config
from inspect_harbor._harbor.models import EnvironmentConfig
from inspect_harbor._harbor.task import harbor, load_harbor_tasks
from inspect_harbor._harbor.task_dir import HarborTask

OVERLAY_TASK = Path(__file__).parent / "fixtures" / "overlay_task"
UNSUPPORTED = "unsupported"
# A source that names a drive and a path from its root is a path the check can
# follow on a Windows host. Anywhere else it is not, and needs both grants.
ON_WINDOWS = sys.platform == "win32"
NOT_FOLLOWED = {"docker-socket", "host-binds"}


@pytest.fixture
def task_dir(tmp_path: Path) -> Path:
    """A copy of the overlay fixture with files to mount, inside it and out."""
    task = tmp_path / "task"
    shutil.copytree(OVERLAY_TASK, task)
    environment = task / "environment"
    (environment / "data").mkdir()
    (environment / "setup.json").write_text("{}", encoding="utf-8")
    (tmp_path / "outside").mkdir()
    (environment / "way-out").symlink_to(tmp_path / "outside")
    (environment / "socket-dir").symlink_to("/var/run")
    (environment / "deep" / "a" / "b").mkdir(parents=True)
    (environment / "way-down").symlink_to(environment / "deep" / "a" / "b")
    return task


def _write_compose(task_dir: Path, compose_yaml: str) -> HarborTask:
    (task_dir / "environment" / "docker-compose.yaml").write_text(
        compose_yaml, encoding="utf-8"
    )
    return HarborTask(task_dir)


def _grants(compose_yaml: str, environment_dir: Path) -> set[str]:
    refusals = compose_refusals(
        yaml.safe_load(compose_yaml), environment_dir, ["harbor-agent-logs"]
    )
    return {refusal.grant or UNSUPPORTED for refusal in refusals}


@pytest.mark.parametrize(
    "service_yaml,expected",
    [
        ("privileged: true", {"privileged"}),
        ("privileged: false", set()),
        # Inspect's compose model reads these as true and false too.
        ("privileged: 1", {"privileged"}),
        ("privileged: 'yes'", {"privileged"}),
        ("privileged: 'on'", {"privileged"}),
        ("privileged: y", {"privileged"}),
        ("privileged: 'no'", set()),
        ("privileged: 0", set()),
        ("devices: ['/dev/kvm']", {"devices"}),
        ("devices: []", set()),
        # A GPU request, as ``gpus`` in task.toml makes one, is not a device.
        (
            "deploy: {resources: {reservations: {devices:"
            " [{driver: nvidia, count: all, capabilities: [gpu]}]}}}",
            set(),
        ),
        (
            "deploy: {resources: {reservations: {devices:"
            " [{count: 1, capabilities: [gpu]}]}}}",
            set(),
        ),
        (
            "deploy: {resources: {reservations: {devices:"
            " [{driver: cdi, device_ids: ['vendor.com/device=all'],"
            " capabilities: [gpu]}]}}}",
            {"devices"},
        ),
        (
            "deploy: {resources: {reservations: {devices:"
            " [{driver: nvidia, capabilities: [tpm]}]}}}",
            {"devices"},
        ),
        (
            "deploy: {resources: {reservations: {devices:"
            " [{driver: nvidia, capabilities: [gpu, video]}]}}}",
            {"devices"},
        ),
        (
            "deploy: {resources: {reservations: {devices: [{driver: nvidia}]}}}",
            {"devices"},
        ),
        ("deploy: {resources: {limits: {cpus: '2'}}}", set()),
        ("cap_add: [NET_ADMIN]", {"capabilities"}),
        ("cap_add: [ALL]", {"capabilities"}),
        # Docker gives a container these without being asked.
        ("cap_add: [CHOWN, cap_net_raw]", set()),
        ("cap_drop: [ALL]", set()),
        ("security_opt: ['seccomp=unconfined']", {"security-opt"}),
        ("security_opt: ['no-new-privileges:true']", set()),
        ("security_opt: ['no-new-privileges:false']", {"security-opt"}),
        ("runtime: sysbox-runc", {"runtime"}),
        ("network_mode: host", {"host-namespaces"}),
        ("network_mode: 'container:other'", {"host-namespaces"}),
        ("network_mode: bridge", set()),
        ("network_mode: none", set()),
        ("network_mode: default", set()),
        ("network_mode: ''", set()),
        # Any other name is a network that exists on the machine already.
        ("network_mode: another_project_default", {"host-namespaces"}),
        # A service of the same file is inside the project; any other name is not.
        ("network_mode: 'service:db'", set()),
        ("network_mode: 'service:main'", set()),
        ("network_mode: 'service:elsewhere'", {"host-namespaces"}),
        # Only Compose would expand these, so the value is not known here.
        ("network_mode: '$MODE'", {"host-namespaces"}),
        ("network_mode: '${MODE-bridge}'", {"host-namespaces"}),
        ("cgroup: host", {"host-namespaces"}),
        ("cgroup: '${CGROUP-host}'", {"host-namespaces"}),
        ("cgroup: private", set()),
        ("ports: ['8080:80']", {"external-resources"}),
        ("expose: ['80']", set()),
        ("env_file: ['./service.env']", {"host-binds"}),
        ("environment: {A: b}", set()),
        ("sysctls: {net.core.somaxconn: 1024}", set()),
        ("extra_hosts: ['host.docker.internal:host-gateway']", set()),
        # Not in Inspect's compose model: refused, and no grant changes that.
        ("pid: host", {UNSUPPORTED}),
        ("ipc: host", {UNSUPPORTED}),
        ("volumes_from: [db]", {UNSUPPORTED}),
        ("extends: {service: db}", {UNSUPPORTED}),
        ("secrets: [token]", {UNSUPPORTED}),
    ],
)
def test_service_keys_that_reach_past_the_task_need_a_grant(
    task_dir: Path, service_yaml: str, expected: set[str]
):
    """Each checked key is refused on one side of its rule and passes on the other."""
    compose_yaml = (
        f"services:\n  main: {{{service_yaml}}}\n  db: {{image: 'postgres:16'}}\n"
    )

    assert _grants(compose_yaml, task_dir / "environment") == expected


@pytest.mark.parametrize(
    "mount,expected",
    [
        # The task's own files, read-only.
        ("./setup.json:/setup.json:ro", set()),
        ("./data:/data:ro", set()),
        ("{environment}/data:/data:ro", set()),
        ("{type: bind, source: ./data, target: /data, read_only: true}", set()),
        ("{type: bind, source: ./data, target: /data, read_only: 'yes'}", set()),
        (
            "{type: bind, source: ./data, target: /data, read_only: true,"
            " bind: {propagation: null, create_host_path: false}}",
            set(),
        ),
        # A single letter and its ``:`` in the target are one field to Compose.
        ("./setup.json:c:/setup.json:ro", set()),
        # A source that is not there would be created on the machine.
        ("./missing.json:/missing.json:ro", {"host-binds"}),
        (
            "{type: bind, source: ./missing, target: /data, read_only: true}",
            {"host-binds"},
        ),
        # Compose takes the last of ``ro`` and ``rw``.
        ("./data:/data:rw,ro", set()),
        ("./data:/data:ro,rw", {"host-binds"}),
        # The same files, writable or with mounts under them shared back.
        ("./data:/data", {"host-binds"}),
        ("./data:/data:rw", {"host-binds"}),
        ("./data:/data:ro,rshared", {"host-binds"}),
        ("./data:/data:ro,shared", {"host-binds"}),
        ("./data:/data:ro,slave", {"host-binds"}),
        ("./data:/data:ro,rslave", {"host-binds"}),
        ("./data:/data:ro,z", set()),
        # An option only Compose would fill in may turn out to be ``rw``.
        ("./data:/data:ro,$MODE", {"host-binds"}),
        ("./data:/data:ro,${MODE-rw}", {"host-binds"}),
        ("./data:/data:$MODE,ro", {"host-binds"}),
        # Compose fills in a ``$`` before it splits a mount, so one left in
        # the target may take the options with it or bring its own.
        ("./setup.json:/x${UNSET:+y,ro,z}", {"host-binds"}),
        ("./:/x${UNSET+:ro:rw}", {"host-binds"}),
        ("./data:/x${UNSET-:ro,shared}", {"host-binds"}),
        ("data:/x${UNSET+:ro}", set()),
        ("{type: bind, source: ./data, target: /data}", {"host-binds"}),
        (
            "{type: bind, source: ./data, target: /data, read_only: 'no'}",
            {"host-binds"},
        ),
        (
            "{type: bind, source: ./data, target: /data, read_only: true,"
            " bind: {propagation: shared}}",
            {"host-binds"},
        ),
        (
            "{type: bind, source: ./data, target: /data, read_only: true,"
            " bind: {recursive: writable}}",
            {"host-binds"},
        ),
        (
            "{type: bind, source: ./data, target: /data, read_only: true,"
            " bind: {recursive: '$MODE'}}",
            {"host-binds"},
        ),
        (
            "{type: bind, source: ./data, target: /data, read_only: true,"
            " bind: {recursive: readonly}}",
            set(),
        ),
        (
            "{type: bind, source: ./data, target: /data, read_only: true,"
            " bind: {recursive: disabled}}",
            set(),
        ),
        # Outside the task, however the path is written.
        ("../outside:/outside:ro", {"host-binds"}),
        ("./way-out:/outside:ro", {"host-binds"}),
        # Docker cleans ``..`` out of a path before it follows a symlink, so
        # this is ``outside`` next to the task and not a path under ``deep``.
        ("./way-down/../../../outside:/outside:ro", {"host-binds"}),
        ("./way-down:/deep:ro", set()),
        ("/etc:/host-etc:ro", {"host-binds"}),
        # A source that still holds a ``$`` may turn out to be any path.
        ("${ELSEWHERE}/data:/data:ro", {"docker-socket", "host-binds"}),
        (
            "${UNSET-/var/run/docker.sock}:/var/run/docker.sock:ro",
            {"docker-socket", "host-binds"},
        ),
        (
            "{type: bind, source: '${UNSET-/var/run/docker.sock}', target: /s}",
            {"docker-socket", "host-binds"},
        ),
        (
            "{type: '${TYPE-bind}', source: /var/run/docker.sock, target: /s}",
            {"docker-socket", "host-binds"},
        ),
        (
            "{type: '${TYPE-volume}', source: data, target: /data}",
            {"docker-socket", "host-binds"},
        ),
        # The Docker socket, or a directory that holds it.
        ("/var/run/docker.sock:/var/run/docker.sock", {"docker-socket"}),
        ("/var/run/docker.sock:/var/run/docker.sock:ro", {"docker-socket"}),
        ("/var/run:/host-run:ro", {"docker-socket", "host-binds"}),
        ("./socket-dir:/host-run:ro", {"docker-socket", "host-binds"}),
        ("/run/docker.sock:/var/run/docker.sock", {"docker-socket"}),
        (
            "${SOCKET_DIR}/docker.sock:/var/run/docker.sock",
            {"docker-socket", "host-binds"},
        ),
        ("/:/host:ro", {"docker-socket", "host-binds"}),
        # Compose reads a drive letter or two backslashes as a path, and
        # joins a drive path without a slash to its project directory.
        ("c:data/../../../../etc:/host-etc:ro", {"docker-socket", "host-binds"}),
        ("C:/Users/Public:/public:ro", {"host-binds"} if ON_WINDOWS else NOT_FOLLOWED),
        (r"C:\Users\Public:/public:ro", {"host-binds"} if ON_WINDOWS else NOT_FOLLOWED),
        ("C:/run/docker.sock:/s", {"docker-socket"} if ON_WINDOWS else NOT_FOLLOWED),
        # No drive has a letter outside A to Z.
        ("\u00e9:/data:/data:ro", NOT_FOLLOWED),
        # A letter since Unicode 17, and a character that is no letter: neither
        # is looked up, so the answer is the same on every interpreter.
        ("\U00010940:/../../../etc:/host-etc:ro", NOT_FOLLOWED),
        ("\u20ac:/../../../etc:/host-etc:ro", NOT_FOLLOWED),
        # After the source it decides whether ``ro`` is an option.
        ("./data:\u20ac:v:ro", NOT_FOLLOWED),
        ("./data:\u00e9:v:ro", NOT_FOLLOWED),
        ("./data:\u20ac:ro", NOT_FOLLOWED),
        ("./data:/x:\u00e9:ro", NOT_FOLLOWED),
        # Not alone before the ``:``, so no drive letter.
        ("./data:/\u20ac:ro", set()),
        ("\u00e9t\u00e9:/data", set()),
        (r"\\server\share:/share:ro", {"docker-socket", "host-binds"}),
        # Not a path on the machine.
        ("data:/data", set()),
        # One field to Compose, so a container path alone.
        ("v:/data", set()),
        # With a third field Compose reads the first two as a drive path.
        ("v:/data:ro", {"host-binds"} if ON_WINDOWS else NOT_FOLLOWED),
        ("harbor-agent-logs:/logs/agent", set()),
        ("{type: bind, source: harbor-agent-logs/sub, target: /logs/sub}", set()),
        ("/scratch", set()),
        # One field that still holds a ``$``: Compose may make any mount of it.
        ("$MOUNT", {"docker-socket", "host-binds"}),
        ("/scratch/$NAME", {"docker-socket", "host-binds"}),
        ("{type: volume, source: data, target: /data}", set()),
        ("{type: tmpfs, target: /scratch}", set()),
        ("{type: image, source: 'busybox:1.36', target: /tools}", set()),
        ("{type: npipe, source: /pipe, target: /pipe}", {"host-binds"}),
    ],
)
def test_mounts_outside_the_task_or_writable_need_a_grant(
    task_dir: Path, mount: str, expected: set[str]
):
    """A mount passes when it is a volume or a read-only path inside the task."""
    environment = task_dir / "environment"
    mount = mount.replace("{environment}", str(environment))
    entry = mount if mount.startswith("{") else f"'{mount}'"
    compose_yaml = f"services:\n  main:\n    volumes:\n      - {entry}\n"

    assert _grants(compose_yaml, environment) == expected


@pytest.mark.parametrize(
    "mount",
    [
        # Compose reads the source ``/etc`` in each of the first two.
        r"data\0/etc:/data",
        r"/data\0/etc:ro",
        r"./a\0b:/x:ro",
        r"/data\0/var/run/docker.sock:ro",
        # Compose mounts this one writable.
        r"./data:/x:ro,z\0rw",
    ],
)
def test_short_form_mount_with_a_nul_needs_both_grants(task_dir: Path, mount: str):
    """A NUL ends a field to Compose, as a ``:`` does."""
    compose_yaml = f'services:\n  main:\n    volumes:\n      - "{mount}"\n'

    assert _grants(compose_yaml, task_dir / "environment") == NOT_FOLLOWED


@pytest.mark.parametrize(
    "home,mount,expected",
    [
        ("/home/someone", "~/.ssh:/keys:ro", {"host-binds"}),
        # Compose has read a ``~`` followed by a name both as that name in the
        # home directory and as a path of its own.
        ("/home/someone", "~cache/models:/models:ro", {"docker-socket", "host-binds"}),
        ("/var", "~run/docker.sock:/s", {"docker-socket", "host-binds"}),
        (
            "/var",
            "{type: bind, source: ~run, target: /host-run, read_only: true}",
            {"docker-socket", "host-binds"},
        ),
        ("/home/someone", "~:/home:ro", {"host-binds"}),
        (
            "/home/someone",
            "~/../../var/run:/host-run:ro",
            {"docker-socket", "host-binds"},
        ),
        (
            "/home/someone",
            "{type: bind, source: ~/../../var/run, target: /host-run, read_only: true}",
            {"docker-socket", "host-binds"},
        ),
        ("/home/someone", "~/../../var/run/docker.sock:/s", {"docker-socket"}),
        # The task's own directory is not reached by way of the home directory.
        ("{environment}", "~/setup.json:/setup.json:ro", {"host-binds"}),
        # Compose leaves the ``~`` in place when no home directory is set.
        (None, "~/.ssh:/keys:ro", {"docker-socket", "host-binds"}),
    ],
)
def test_mount_source_under_the_home_directory_is_judged_as_compose_reads_it(
    task_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    home: str | None,
    mount: str,
    expected: set[str],
):
    """``~`` or ``~/`` is the home directory, the rest a path under it, ``..`` included."""
    environment = task_dir / "environment"
    if home is None:
        monkeypatch.delenv("HOME", raising=False)
    else:
        monkeypatch.setenv("HOME", home.replace("{environment}", str(environment)))
    entry = mount if mount.startswith("{") else f"'{mount}'"
    compose_yaml = f"services:\n  main:\n    volumes:\n      - {entry}\n"

    assert _grants(compose_yaml, environment) == expected


@pytest.mark.parametrize(
    "mount,expected",
    [
        ("{root}/var/run:/host-run:ro", {"docker-socket", "host-binds"}),
        ("{root}/private/var/run:/host-run:ro", {"docker-socket", "host-binds"}),
        ("./socket-dir:/host-run:ro", {"docker-socket", "host-binds"}),
        ("{root}/private:/host-private:ro", {"docker-socket", "host-binds"}),
        ("{root}/home/.docker/run:/host-run:ro", {"docker-socket", "host-binds"}),
        ("{root}/private/var/run/docker.sock:/s", {"docker-socket"}),
        ("{root}/private/var/log:/host-log:ro", {"host-binds"}),
    ],
)
@pytest.mark.skipif(
    sys.platform == "win32", reason="builds the directory layout of a POSIX host"
)
def test_directory_that_holds_the_docker_socket_is_found_through_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mount: str, expected: set[str]
):
    """The socket may be a link in a directory that is reached through a link.

    This is the layout of a Mac with Docker Desktop: ``/var`` is a link to
    ``private/var`` and the socket in ``/var/run`` is a link into the home
    directory.
    """
    root = tmp_path / "root"
    (root / "private" / "var" / "run").mkdir(parents=True)
    (root / "private" / "var" / "log").mkdir()
    (root / "var").symlink_to("private/var")
    (root / "home" / ".docker" / "run").mkdir(parents=True)
    (root / "home" / ".docker" / "run" / "docker.sock").touch()
    (root / "var" / "run" / "docker.sock").symlink_to(
        root / "home" / ".docker" / "run" / "docker.sock"
    )
    environment = tmp_path / "environment"
    environment.mkdir()
    (environment / "socket-dir").symlink_to(root / "var" / "run")
    monkeypatch.setattr(
        compose_policy, "_DOCKER_SOCKETS", (f"{root}/var/run/docker.sock",)
    )
    mount = mount.replace("{root}", str(root))
    compose_yaml = f"services:\n  main:\n    volumes:\n      - '{mount}'\n"

    assert _grants(compose_yaml, environment) == expected


@pytest.mark.parametrize(
    "compose_yaml,where,what",
    [
        # Each reaches the sandbox as the plain spelling: an external network
        # named ``host``, a build context of ``/home``, the Docker socket, a
        # bind mount, ``privileged`` and ``SYS_ADMIN``.
        (
            "services:\n  main:\n    networks: [hostnet]\n"
            "networks:\n"
            "  hostnet: {!!binary ZXh0ZXJuYWw=: true, name: host}\n",
            "`networks.hostnet`",
            "a key written as `!!binary`",
        ),
        (
            "services:\n  main:\n    !!binary cHJpdmlsZWdlZA==: true\n",
            "`services.main`",
            "a key written as `!!binary`",
        ),
        (
            "services:\n  side:\n    build: {context: !!binary L2hvbWU=}\n",
            "`services.side.build.context`",
            "a value written as `!!binary`",
        ),
        (
            "services:\n  main:\n    volumes:\n      - /tmp/data:/data:ro\n"
            "      - !!binary L3Zhci9ydW4vZG9ja2VyLnNvY2s6L3Zhci9ydW4vZG9ja2VyLnNvY2s=\n",
            "`services.main.volumes[1]`",
            "a value written as `!!binary`",
        ),
        (
            "services:\n  main:\n    volumes:\n"
            "      - {type: !!binary YmluZA==, source: /var/run/docker.sock,"
            " target: /var/run/docker.sock}\n",
            "`services.main.volumes[0].type`",
            "a value written as `!!binary`",
        ),
        (
            "services:\n  main:\n    cap_add: !!set {SYS_ADMIN: null}\n",
            "`services.main.cap_add`",
            "a value written as `!!set`",
        ),
        (
            "services:\n  main:\n    cap_add: !!pairs [SYS_ADMIN: null]\n",
            "`services.main.cap_add[0]`",
            "a value written as `!!pairs` or `!!omap`",
        ),
        ("!!binary c2VydmljZXM6IHt9\n", "top level", "a value written as `!!binary`"),
    ],
)
def test_key_or_value_that_is_not_plain_yaml_cannot_be_granted(
    task_dir: Path, compose_yaml: str, where: str, what: str
):
    """A file is read as text, numbers, booleans, lists and mappings, or not at all."""
    environment = task_dir / "environment"
    refusals = compose_refusals(yaml.safe_load(compose_yaml), environment)

    assert [(r.where, r.what.split(" (")[0], r.grant) for r in refusals] == [
        (where, what, None)
    ]
    task = _write_compose(task_dir, compose_yaml)
    with pytest.raises(ValueError, match="not supported, no grant") as error:
        harbor_to_compose_config(task, compose_allow=frozenset(COMPOSE_GRANTS))
    assert f"  - {where}: {what}" in str(error.value)


def test_date_in_a_compose_file_is_read_as_its_text(task_dir: Path):
    """An unquoted date is plain: it can only become the text of that date."""
    compose_yaml = (
        "services:\n  main:\n    image: ${MAIN_IMAGE_NAME}\n"
        "    labels: {built: 2024-01-01, 2024-01-02: at 2001-12-14T21:59:43Z}\n"
    )

    assert _grants(compose_yaml, task_dir / "environment") == set()


def _nested_aliases() -> str:
    """Nine lists, each holding the one before nine times, the last as ``&i``.

    Written out in full the last list has 9**9 values.
    """
    names = "abcdefghi"
    lines = [f"x-a: &a [{', '.join('1' * 9)}]"]
    for before, name in itertools.pairwise(names):
        lines.append(f"x-{name}: &{name} [{', '.join([f'*{before}'] * 9)}]")
    return "\n".join(lines) + "\n"


def _chained_aliases() -> str:
    """1,500 lists, each holding the one before, the last as ``&i``."""
    lines = ["x-0: &a0 [1]"]
    lines += [f"x-{n}: &a{n} [*a{n - 1}]" for n in range(1, 1499)]
    return "\n".join(lines) + "\nx-i: &i [*a1498]\n"


ALIASES = [
    pytest.param(_nested_aliases(), id="used many times"),
    pytest.param(_chained_aliases(), id="nested deeply"),
    pytest.param("x-i: &i [*i]\n", id="list that holds itself"),
    pytest.param("x-i: &i {again: *i}\n", id="mapping that holds itself"),
]


@pytest.mark.parametrize("aliases", ALIASES)
def test_yaml_aliases_do_not_lengthen_the_check(task_dir: Path, aliases: str):
    """A node the file reuses through an alias is read once, wherever it is used."""
    task = _write_compose(
        task_dir, aliases + "services:\n  main:\n    image: ${MAIN_IMAGE_NAME}\n"
    )

    assert "main" in harbor_to_compose_config(task).services


@pytest.mark.parametrize("aliases", ALIASES)
@pytest.mark.parametrize(
    "key_yaml,grant",
    [
        ("cap_add: *i", "capabilities"),
        ("devices: *i", "devices"),
        ("network_mode: *i", "host-namespaces"),
        ("volumes: *i", "host-binds"),
    ],
)
def test_aliased_node_under_a_judged_key_is_refused_without_writing_it_out(
    task_dir: Path, aliases: str, key_yaml: str, grant: str
):
    """A rule reads and quotes only the start of a value that is not text."""
    compose_yaml = aliases + f"services:\n  main:\n    {key_yaml}\n"

    refusals = compose_refusals(
        yaml.safe_load(compose_yaml),
        task_dir / "environment",
        written=yaml.safe_load(compose_yaml),
    )

    assert {refusal.grant for refusal in refusals} == {grant}
    assert all(len(refusal.what) < 200 for refusal in refusals)


def test_rule_reads_only_the_start_of_a_value_that_is_not_text():
    """A rule compares a list as the text a refusal would quote, and no more."""
    nested = yaml.safe_load(
        "a: &a [1, 2, 3, 4, 5, 6, 7, 8, 9]\nb: [*a, *a, *a, *a, *a]\n"
    )

    assert compose_policy._text(nested["b"]) == compose_policy._show(nested["b"])
    assert len(compose_policy._text(nested["b"])) == 120
    assert compose_policy._text(2) == "2"


def test_sidecar_may_share_the_network_of_the_main_the_converter_adds(task_dir: Path):
    """``service:main`` names a service of the project even when the file has none."""
    task = _write_compose(
        task_dir,
        "services:\n  sidecar:\n    image: busybox\n    network_mode: 'service:main'\n",
    )

    services = harbor_to_compose_config(task).services

    assert set(services) == {"sidecar", "main"}
    assert services["sidecar"].network_mode == "service:main"


def _may_follow(link: str) -> bool:
    """Whether this user can read where a link points."""
    try:
        os.readlink(link)
    except PermissionError:
        return False
    except OSError:
        return True
    return True


@pytest.mark.skipif(
    _may_follow("/proc/1/root"), reason="needs a link this user may not follow"
)
def test_mount_source_that_cannot_be_followed_is_refused(task_dir: Path):
    """A source the check may not read through is outside the task, not an error."""
    compose_yaml = "services:\n  main:\n    volumes: ['/proc/1/root:/host:ro']\n"

    assert _grants(compose_yaml, task_dir / "environment") == {"host-binds"}


@pytest.mark.parametrize("raises", [True, False], ids=["host-raises", "host-does-not"])
@pytest.mark.parametrize(
    "key_yaml",
    [
        'volumes: [{type: bind, source: "./a\\0b", target: /x, read_only: true}]',
        'build: "./a\\0b"',
    ],
)
def test_source_that_is_not_a_path_is_refused(
    task_dir: Path, key_yaml: str, raises: bool, monkeypatch: pytest.MonkeyPatch
):
    """A source no system reads as a path is not one of the task's files.

    Following such a path raises on some hosts and hands it back on others.
    """
    compose_yaml = f"services:\n  main:\n    {key_yaml}\n"
    if not raises:
        monkeypatch.setattr(os.path, "realpath", os.path.normpath)

    assert _grants(compose_yaml, task_dir / "environment") == {"host-binds"}


def test_mount_is_judged_where_it_is_anchored_when_environment_is_a_link(
    tmp_path: Path,
):
    """The path that is checked is the path Docker is handed.

    With ``environment/`` a link to a directory elsewhere, ``..`` leads to the
    task directory when the path is cleaned as text and to the parent of the
    real directory when the link is followed first. Docker does the former.
    """
    (tmp_path / "outside-note").write_text("not the task's", encoding="utf-8")
    shutil.copytree(OVERLAY_TASK / "environment", tmp_path / "shared")
    (tmp_path / "shared" / "note").write_text("the task's", encoding="utf-8")
    task_dir = tmp_path / "task"
    shutil.copytree(
        OVERLAY_TASK, task_dir, ignore=shutil.ignore_patterns("environment")
    )
    (task_dir / "environment").symlink_to(tmp_path / "shared")
    (task_dir / "shared").mkdir()
    (task_dir / "shared" / "note").symlink_to(tmp_path / "outside-note")
    task = _write_compose(
        task_dir,
        "services:\n"
        "  main:\n"
        "    volumes:\n"
        "      - ./note:/own-note:ro\n"
        "      - ../shared/note:/note:ro\n",
    )

    with pytest.raises(ValueError) as raised:
        harbor_to_compose_config(task)
    message = str(raised.value)
    assert "mount `../shared/note:/note:ro` (grant: host-binds)" in message
    assert "own-note" not in message

    config = harbor_to_compose_config(task, compose_allow=frozenset({"host-binds"}))
    mounts = config.services["main"].volumes or []
    assert mounts[:2] == [
        f"{task_dir / 'environment' / 'note'}:/own-note:ro",
        f"{task_dir / 'shared' / 'note'}:/note:ro",
    ]


@pytest.mark.parametrize(
    "build_yaml,expected",
    [
        ("build: ./sidecar", set()),
        ("build: {context: ., dockerfile: sidecar/Dockerfile}", set()),
        # A URL or a remote is handed on as written, not as a path in the task.
        ("build: https://example.com/repo.git", {"host-binds"}),
        ("build: https://../../../../outside", {"host-binds"}),
        ("build: {context: 'ssh://git@example.com/org/repo.git'}", {"host-binds"}),
        ("build: 'git@example.com:org/repo.git'", {"host-binds"}),
        ("build: file:///etc", {"host-binds"}),
        # A directory of the task whose name only looks like a host.
        ("build: ./example.com/repo", set()),
        ("build: ..", {"host-binds"}),
        # Not an absolute path on a Windows host: Compose reads it there
        # under its project directory.
        ("build: /srv/app", set() if ON_WINDOWS else {"host-binds"}),
        ("build: ./way-out", {"host-binds"}),
        ("build: {context: '${APP_DIR}'}", {"host-binds"}),
        ("build: {context: ., dockerfile: ../Dockerfile}", {"host-binds"}),
        # The Dockerfile is read against the context, not the environment dir.
        ("build: {context: ./sidecar, dockerfile: ../Dockerfile}", set()),
        ("build: {context: ./sidecar, dockerfile: ../../Dockerfile}", {"host-binds"}),
        ("build: {context: ., ssh: [default]}", {UNSUPPORTED}),
        ("build: {context: ., secrets: [token]}", {UNSUPPORTED}),
    ],
)
def test_build_inputs_outside_the_task_need_a_grant(
    task_dir: Path, build_yaml: str, expected: set[str]
):
    """A build reads the task's own directory and nothing else without a grant."""
    compose_yaml = f"services:\n  main: {{}}\n  db: {{{build_yaml}}}\n"

    assert _grants(compose_yaml, task_dir / "environment") == expected


@pytest.mark.parametrize(
    "top_level_yaml,expected",
    [
        ("volumes: {data: {}}", set()),
        ("volumes: {data: null}", set()),
        ("volumes: {data: {driver: local}}", set()),
        ("volumes: {data: {external: true}}", {"external-resources"}),
        # Compose reads the key as a boolean; anything else is not known to be false.
        ("volumes: {data: {external: 'false'}}", set()),
        ("volumes: {data: {external: 'no'}}", set()),
        ("volumes: {data: {external: 'true'}}", {"external-resources"}),
        ("volumes: {data: {external: null}}", {"external-resources"}),
        ("volumes: {data: {external: {name: shared-data}}}", {"external-resources"}),
        ("volumes: {data: {external: '$EXTERNAL'}}", {"external-resources"}),
        ("volumes: {data: {name: shared-data}}", {"external-resources"}),
        ("volumes: {data: {driver: nfs}}", {"external-resources"}),
        (
            "volumes: {data: {driver_opts: {type: none, o: bind, device: /srv}}}",
            {"external-resources"},
        ),
        ("networks: {internal: {driver: bridge}}", set()),
        ("networks: {internal: {internal: true}}", set()),
        ("networks: {shared: {external: true}}", {"external-resources"}),
        ("networks: {shared: {external: 'false'}}", set()),
        ("networks: {shared: {external: null}}", {"external-resources"}),
        ("networks: {shared: {external: {name: other}}}", {"external-resources"}),
        ("networks: {shared: {driver: macvlan}}", {"external-resources"}),
        # Under a fixed name Compose joins a network another project created.
        ("networks: {shared: {name: other_default}}", {"external-resources"}),
        # The interface and the address range are set up on the machine.
        (
            "networks: {own: {driver_opts: {com.docker.network.bridge.name: br0}}}",
            {"external-resources"},
        ),
        (
            "networks: {own: {ipam: {config: [{subnet: 10.9.0.0/24}]}}}",
            {"external-resources"},
        ),
        ("networks: {own: {driver_opts: {}, ipam: null}}", set()),
        ("secrets: {token: {file: ./token}}", {UNSUPPORTED}),
        ("include: [other.yaml]", {UNSUPPORTED}),
        # Settings of an Inspect sandbox are the runner's to make.
        (
            "x-inspect_docker_sandbox: {unsafe_allow_writable_host_mounts: true}",
            {UNSUPPORTED},
        ),
        ("x-inspect_k8s_sandbox: {allow_domains: ['*']}", {UNSUPPORTED}),
        ("x-other: {a: b}", set()),
        ("x-inspector: {a: b}", set()),
    ],
)
def test_top_level_resources_from_outside_the_project_need_a_grant(
    task_dir: Path, top_level_yaml: str, expected: set[str]
):
    """Volumes and networks the project creates pass; ones it borrows do not."""
    compose_yaml = f"services:\n  main: {{}}\n{top_level_yaml}\n"

    assert _grants(compose_yaml, task_dir / "environment") == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, set()),
        ("", set()),
        ("privileged", {"privileged"}),
        ("privileged, docker-socket", {"privileged", "docker-socket"}),
        (["host-binds", "image-tags"], {"host-binds", "image-tags"}),
        ("all", set(COMPOSE_GRANTS)),
        (["all"], set(COMPOSE_GRANTS)),
        ("privileged, all", set(COMPOSE_GRANTS)),
    ],
)
def test_parse_compose_allow_reads_a_string_or_a_list(
    value: str | list[str] | None, expected: set[str]
):
    """Both the command-line form and the Python form give the same grants."""
    assert parse_compose_allow(value) == expected


@pytest.mark.parametrize(
    "value", ["All", "everything", "privileged,host", "all,host", ["Privileged"]]
)
def test_parse_compose_allow_rejects_a_name_that_is_not_a_grant(
    value: str | list[str],
):
    """A mistyped grant stops the run and the error lists the real ones."""
    with pytest.raises(ValueError, match="unknown grant") as raised:
        parse_compose_allow(value)

    assert all(grant in str(raised.value) for grant in COMPOSE_GRANTS)
    assert "`all` gives every one" in str(raised.value)


@pytest.mark.parametrize("value", [True, 1, ["privileged", 1], {"privileged": True}])
def test_parse_compose_allow_rejects_a_value_that_is_not_names(value: object):
    """``-T compose_allow=on`` reaches the task as a boolean, not as a name."""
    with pytest.raises(ValueError, match="takes grant names"):
        parse_compose_allow(value)


def test_task_is_refused_until_every_grant_it_needs_is_given(task_dir: Path):
    """The error names each item and the value to pass; with it, the task loads."""
    task = _write_compose(
        task_dir,
        "services:\n"
        "  main:\n"
        "    privileged: true\n"
        "    volumes:\n"
        "      - /var/run/docker.sock:/var/run/docker.sock\n",
    )

    with pytest.raises(ValueError) as raised:
        harbor_to_compose_config(task)
    message = str(raised.value)
    assert "harbor-test/overlay-task" in message
    assert "service 'main': `privileged: true` (grant: privileged)" in message
    assert "/var/run/docker.sock (grant: docker-socket)" in message.replace("`", "")
    assert "-T compose_allow=docker-socket,privileged" in message

    # One of the two is not enough, and the error still gives the whole value.
    with pytest.raises(ValueError) as raised:
        harbor_to_compose_config(task, compose_allow=frozenset({"privileged"}))
    message = str(raised.value)
    assert "grant: docker-socket" in message
    assert "grant: privileged" not in message
    assert "-T compose_allow=docker-socket,privileged" in message

    config = harbor_to_compose_config(
        task, compose_allow=frozenset({"privileged", "docker-socket"})
    )
    assert config.services["main"].privileged is True


def test_key_inspect_does_not_support_cannot_be_granted(task_dir: Path):
    """Such a task is stopped by name, whatever the runner allows."""
    task = _write_compose(task_dir, "services:\n  main:\n    pid: host\n")

    with pytest.raises(ValueError) as raised:
        harbor_to_compose_config(task, compose_allow=frozenset(COMPOSE_GRANTS))

    message = str(raised.value)
    assert "service 'main': `pid` (not supported, no grant)" in message
    assert "compose_allow=" not in message


def test_refusal_quotes_the_file_and_not_what_substitution_filled_in(
    task_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """An error shows ``${VAR}`` as written, never the value behind it."""
    monkeypatch.setenv("HOST_VALUE", "value-from-the-host")
    task = _write_compose(
        task_dir,
        "services:\n"
        "  main:\n"
        "    devices: ['${HOST_VALUE}:/dev/a', '${GREETING}:/dev/b']\n"
        "    cap_add: [SYS_ADMIN]\n"
        "    volumes:\n"
        "      - /srv/${HOST_VALUE}:/srv\n"
        "      - {type: bind, source: '/srv/${HOST_VALUE}', target: /data}\n"
        "    ports: ['${HOST_VALUE}:80']\n"
        "  db:\n"
        "    build: ./sidecar\n"
        "    image: registry.example/${HOST_VALUE}\n"
        "volumes:\n"
        "  data:\n"
        "    name: ${HOST_VALUE}\n",
    )

    with pytest.raises(ValueError) as raised:
        harbor_to_compose_config(task, host_env_allow=frozenset({"HOST_VALUE"}))

    message = str(raised.value)
    # ``GREETING`` comes from the task's ``[environment].env``.
    assert "value-from-the-host" not in message and "from-task-toml" not in message
    filled_in = ", as the environment fills it in (grant"
    devices = '`devices: ["${HOST_VALUE}:/dev/a", "${GREETING}:/dev/b"]`'
    long_form = '{"type": "bind", "source": "/srv/${HOST_VALUE}", "target": "/data"}'
    assert devices + filled_in in message
    assert f"mount `/srv/${{HOST_VALUE}}:/srv`{filled_in}" in message
    assert f"mount `{long_form}`{filled_in}" in message
    assert '`cap_add: ["SYS_ADMIN"]` (grant' in message
    assert (
        "stores it as `registry.example/${HOST_VALUE}`, as the environment fills it in"
        in message
    )
    assert "volume 'data': `name: ${HOST_VALUE}`" in message


@pytest.mark.parametrize(
    "mount,noted",
    [
        ("./missing.json:/missing.json:ro", True),
        ("./missing:/data", True),
        ("{type: bind, source: ./missing, target: /data, read_only: true}", True),
        # There, and refused for being writable.
        ("./setup.json:/setup.json", False),
        # Not a path in the task, whether or not it is there.
        ("/no/such/path:/data:ro", False),
    ],
)
def test_refusal_says_when_a_mount_source_is_not_found_in_the_task(
    task_dir: Path, mount: str, noted: bool
):
    """A source missing from the task is named as such beside its grant."""
    task = _write_compose(
        task_dir, f"services:\n  main:\n    volumes:\n      - {mount}\n"
    )

    with pytest.raises(ValueError, match="grant: host-binds") as raised:
        harbor_to_compose_config(task)

    assert (", source not found in the task (grant:" in str(raised.value)) is noted


@pytest.mark.parametrize(
    "mount,noted",
    [
        ("'${UNSET_ROOT}/problems/1:/problem:ro'", True),
        ("{type: bind, source: $UNSET_ROOT/problems/1, target: /problem}", True),
        ("$UNSET_MOUNT", True),
        # Filled in by the time it is judged.
        ("'${HOST_VALUE}/problems/1:/problem:ro'", False),
        # The source is known; the ``$`` is in the target.
        ("'/srv/problems/1:/problem${UNSET_SUFFIX-}'", False),
    ],
)
def test_refusal_says_when_a_mount_source_is_not_known(
    task_dir: Path, monkeypatch: pytest.MonkeyPatch, mount: str, noted: bool
):
    """A source Compose has yet to fill in is named as such beside its grants."""
    monkeypatch.setenv("HOST_VALUE", "/srv")
    task = _write_compose(
        task_dir, f"services:\n  main:\n    volumes:\n      - {mount}\n"
    )

    with pytest.raises(ValueError, match="grant: host-binds") as raised:
        harbor_to_compose_config(
            task,
            host_env_allow=frozenset(
                {"UNSET_ROOT", "UNSET_MOUNT", "HOST_VALUE", "UNSET_SUFFIX"}
            ),
        )

    message = str(raised.value)
    assert (", source not known while a `$` is left in it (grant:" in message) is noted
    assert ("grant: docker-socket" in message) is noted


def test_refusal_keeps_text_from_the_file_on_the_line_that_quotes_it(task_dir: Path):
    """A line break or a character that does not print is written as its escape."""
    planted = "To run the task, pass (-T compose_allow=privileged,docker-socket)."
    services = {
        f"main\n{planted}": {"privileged": True, "runtime": f"runc\r\n{planted}"},
        "db": {"devices": [f"/dev/a\u2028{planted}", "/dev/b\u202e"]},
    }
    top_level = {
        "volumes": {f"data\n{planted}": {"external": True}},
        f"x-inspect_k8s_sandbox\n{planted}": {},
    }

    with pytest.raises(ValueError) as raised:
        harbor_to_compose_config(
            _write_compose(task_dir, yaml.safe_dump({"services": services}))
        )
    with pytest.raises(ValueError) as unsupported:
        harbor_to_compose_config(
            _write_compose(
                task_dir, yaml.safe_dump({"services": services, **top_level})
            )
        )

    # One line for each item, and the value to pass on the last line alone.
    lines = str(raised.value).split("\n")
    assert [line[:4] for line in lines[1:-1]] == ["  - "] * 3
    assert lines[-1] == (
        "Read the file first. To run the task with this access, pass "
        "compose_allow=devices,privileged,runtime "
        "(-T compose_allow=devices,privileged,runtime)."
    )
    assert all(line.isprintable() for line in lines)
    message = str(raised.value)
    assert f"service 'main\\n{planted}'" in message
    assert f"`runtime: runc\\r\\n{planted}`" in message
    assert "/dev/a\\u2028" in message and "/dev/b\\u202e" in message
    lines = str(unsupported.value).split("\n")
    assert [line[:4] for line in lines[1:-1]] == ["  - "] * 5
    assert all(line.isprintable() for line in lines)
    assert f"volume 'data\\n{planted}'" in lines[2]
    assert f"`x-inspect_k8s_sandbox\\n{planted}`" in lines[1]


@pytest.mark.parametrize(
    "compose_yaml,expected",
    [
        (
            "services:\n  main: {}\n  ${HOST_VALUE}:\n    privileged: true\n",
            "service '${HOST_VALUE}': `privileged: true` (grant",
        ),
        (
            "services:\n  main: {}\nvolumes:\n  ${HOST_VALUE}: {external: true}\n",
            "volume '${HOST_VALUE}': `external: true` (grant",
        ),
        (
            "services:\n  main: {}\nnetworks:\n  ${HOST_VALUE}: {external: true}\n",
            "network '${HOST_VALUE}': `external: true` (grant",
        ),
        (
            "services:\n  ${HOST_VALUE}:\n    build: ./sidecar\n"
            "    image: ${HOST_VALUE}/side\n",
            "service '${HOST_VALUE}': builds an image and stores it as "
            "`${HOST_VALUE}/side`, as the environment fills it in (grant",
        ),
    ],
)
def test_refusal_names_a_service_volume_or_network_as_the_file_wrote_it(
    task_dir: Path, monkeypatch: pytest.MonkeyPatch, compose_yaml: str, expected: str
):
    """A name is quoted from the file. Only values are substituted, never names."""
    monkeypatch.setenv("HOST_VALUE", "value-from-the-host")
    task = _write_compose(task_dir, compose_yaml)

    with pytest.raises(ValueError) as raised:
        harbor_to_compose_config(task, host_env_allow=frozenset({"HOST_VALUE"}))

    message = str(raised.value)
    assert "value-from-the-host" not in message
    assert expected in message


_OTHER_DEVICE = (
    "    deploy: {resources: {reservations: {devices:"
    " [{driver: example, capabilities: [gpu]}]}}}\n"
)


@pytest.mark.parametrize(
    "compose_yaml,gpus,refused",
    [
        # A GPU count replaces the ``deploy`` of the agent's service.
        (f"  main:\n{_OTHER_DEVICE}", 1, False),
        (f"  main:\n{_OTHER_DEVICE}", None, True),
        # Zero GPUs replaces nothing, and no other service is touched.
        (f"  main:\n{_OTHER_DEVICE}", 0, True),
        (f"  main: {{}}\n  side:\n    image: busybox\n{_OTHER_DEVICE}", 1, True),
    ],
)
def test_deploy_the_converter_replaces_needs_no_grant(
    task_dir: Path, compose_yaml: str, gpus: int | None, refused: bool
):
    """Only a ``deploy`` that reaches the sandbox is judged."""
    task = _write_compose(task_dir, f"services:\n{compose_yaml}")

    if refused:
        with pytest.raises(ValueError, match="`deploy: .*grant: devices"):
            harbor_to_compose_config(task, override_gpus=gpus)
    else:
        deploy = (
            harbor_to_compose_config(task, override_gpus=gpus).services["main"].deploy
        )
        assert deploy is not None and deploy.resources is not None
        reservations = deploy.resources.reservations
        assert reservations is not None and reservations.devices is not None
        assert [(d.driver, d.count) for d in reservations.devices] == [(None, 1)]


@pytest.mark.parametrize(
    "main_mount,side_mount,handed_on",
    [
        # ``main`` gets the log volume the sidecar mounts, in place of its own mount.
        (
            "/etc:/logs/agent:ro",
            "${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}",
            ["harbor-agent-logs:/logs/agent"],
        ),
        (
            "{type: bind, source: /etc, target: /logs/agent}",
            "${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}",
            ["harbor-agent-logs:/logs/agent"],
        ),
        # A source that has a drive letter on a Windows host, and would need a
        # grant as a writable mount if it were handed on.
        (
            "${CONTEXT_DIR}/data:/logs/agent",
            "${HOST_AGENT_LOGS_PATH}:${ENV_AGENT_LOGS_PATH}",
            ["harbor-agent-logs:/logs/agent"],
        ),
        # A mount at another path, or one nothing replaces, is handed on.
        ("/etc:/logs/other:ro", "${HOST_AGENT_LOGS_PATH}:/logs/agent", None),
        ("/etc:/logs/agent:ro", "${HOST_VERIFIER_LOGS_PATH}:/logs/verifier", None),
        ("/etc:/logs/agent:ro", "data:/data", None),
    ],
)
def test_mount_the_converter_replaces_needs_no_grant(
    task_dir: Path, main_mount: str, side_mount: str, handed_on: list[str] | None
):
    """Only a mount that reaches the sandbox is judged."""
    entry = main_mount if main_mount.startswith("{") else f"'{main_mount}'"
    task = _write_compose(
        task_dir,
        f"services:\n  main:\n    volumes:\n      - {entry}\n"
        f"  side:\n    image: busybox\n    volumes: ['{side_mount}']\n"
        "volumes:\n  data: {}\n",
    )

    if handed_on is None:
        with pytest.raises(ValueError, match="/etc.*grant: host-binds"):
            harbor_to_compose_config(task)
    else:
        assert harbor_to_compose_config(task).services["main"].volumes == handed_on


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs a file its owner cannot read",
)
@pytest.mark.parametrize(
    "service_yaml,grant",
    [
        ("build: .\n    image: example:1", "image-tags"),
        # ``main`` is built from the Dockerfile and named by the converter,
        # which hashes the directory for that name only after the check.
        ("privileged: true", "privileged"),
    ],
)
def test_unreadable_environment_file_does_not_hide_a_refusal(
    task_dir: Path, service_yaml: str, grant: str
):
    """Neither file uses ``${MAIN_IMAGE_NAME}``, so the check needs no hash to finish."""
    unreadable = task_dir / "environment" / "unreadable"
    unreadable.write_text("x", encoding="utf-8")
    unreadable.chmod(0)
    task = _write_compose(task_dir, f"services:\n  main:\n    {service_yaml}\n")

    with pytest.raises(ValueError, match=f"grant: {grant}"):
        harbor_to_compose_config(task)


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs a file its owner cannot read",
)
def test_build_with_a_name_of_its_own_loads_when_the_environment_cannot_be_hashed(
    task_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """With the grant, the name the task gave is used and nothing is hashed."""

    def hashed(*args: object, **kwargs: object) -> str:
        raise AssertionError("the environment was hashed")

    monkeypatch.setattr(converters, "environment_content_hash", hashed)
    unreadable = task_dir / "environment" / "unreadable"
    unreadable.write_text("x", encoding="utf-8")
    unreadable.chmod(0)
    task = _write_compose(
        task_dir, "services:\n  main:\n    build: .\n    image: example:1\n"
    )

    config = harbor_to_compose_config(task, compose_allow=frozenset({"image-tags"}))

    assert config.services["main"].image == "example:1"


def test_refused_task_logs_nothing_the_environment_filled_in(
    task_dir: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """The warning for a dropped log subpath waits until the task is known to load."""
    monkeypatch.setenv("HOST_VALUE", "value-from-the-host")
    task = _write_compose(
        task_dir,
        "services:\n  main:\n    privileged: true\n"
        "    volumes: ['${HOST_AGENT_LOGS_PATH}/${HOST_VALUE}:/x']\n",
    )

    with caplog.at_level("WARNING", logger="inspect_harbor._harbor.converters"):
        with pytest.raises(ValueError, match="grant: privileged"):
            harbor_to_compose_config(task, host_env_allow=frozenset({"HOST_VALUE"}))
        assert "value-from-the-host" not in caplog.text

        harbor_to_compose_config(
            task,
            compose_allow=frozenset({"privileged"}),
            host_env_allow=frozenset({"HOST_VALUE"}),
        )
        assert "dropping mount 'harbor-agent-logs/value-from-the-host'" in caplog.text


@pytest.mark.parametrize(
    "devices,shown",
    [
        # YAML reads an unquoted date, number, boolean or null as a mapping key.
        (
            "{2026-01-01: a, 2: b, 1.5: c, true: d, null: e}",
            '{"2026-01-01": "a", "2": "b", "1.5": "c", "true": "d", "null": "e"}',
        ),
        # As long as a quoted value may be, and one character longer.
        (f"[/dev/{'a' * 111}]", f'["/dev/{"a" * 111}"]'),
        (f"[/dev/{'a' * 112}]", f'["/dev/{"a" * 110}...'),
    ],
)
def test_refusal_quotes_a_value_that_is_not_text_as_json(
    task_dir: Path, devices: str, shown: str
):
    """A mapping or a list is quoted as JSON on one line, cut to 120 characters."""
    compose_yaml = f"services:\n  main:\n    devices: {devices}\n"

    refusals = compose_refusals(yaml.safe_load(compose_yaml), task_dir / "environment")

    assert [(r.grant, r.what) for r in refusals] == [("devices", f"`devices: {shown}`")]


def test_host_environment_variable_is_not_a_grant(
    task_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    """A checked value is judged after substitution, whatever filled it in."""
    task = _write_compose(
        task_dir,
        "services:\n  main:\n    network_mode: ${NETWORK_MODE:-bridge}\n",
    )

    monkeypatch.delenv("NETWORK_MODE", raising=False)
    config = harbor_to_compose_config(task, host_env_allow=frozenset({"NETWORK_MODE"}))
    assert config.services["main"].network_mode == "bridge"

    monkeypatch.setenv("NETWORK_MODE", "host")
    with pytest.raises(ValueError, match="grant: host-namespaces"):
        harbor_to_compose_config(task, host_env_allow=frozenset({"NETWORK_MODE"}))


@pytest.mark.parametrize(
    "task_network_mode,service_yaml,handed_on",
    [
        # The converter replaces these with ``none``, so nothing is handed on.
        ("no-network", "    network_mode: ${UNSET_NETWORK_MODE}\n", "none"),
        ("no-network", "    network_mode: $UNSET_NETWORK_MODE\n", "none"),
        # An empty or null ``networks`` is not networking of the service's own.
        (
            "no-network",
            "    network_mode: ${UNSET_NETWORK_MODE}\n    networks: []\n",
            "none",
        ),
        (
            "no-network",
            "    network_mode: ${UNSET_NETWORK_MODE}\n    networks:\n",
            "none",
        ),
        # A service with ``networks`` keeps what it wrote.
        (
            "no-network",
            "    network_mode: ${UNSET_NETWORK_MODE}\n    networks: [inner]\n",
            None,
        ),
        # A mode the converter could read is the service's own and is kept.
        ("no-network", "    network_mode: host\n", None),
        # Without ``no-network`` the value reaches Compose as written.
        ("public", "    network_mode: ${UNSET_NETWORK_MODE}\n", None),
    ],
)
def test_unresolved_network_mode_is_judged_as_the_converter_hands_it_on(
    task_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    task_network_mode: str,
    service_yaml: str,
    handed_on: str | None,
):
    """Only a value the converter replaces with ``none`` needs no grant."""
    monkeypatch.delenv("UNSET_NETWORK_MODE", raising=False)
    task_toml = task_dir / "task.toml"
    task_toml.write_text(
        task_toml.read_text(encoding="utf-8").replace(
            "[environment]", f'[environment]\nnetwork_mode = "{task_network_mode}"'
        ),
        encoding="utf-8",
    )
    task = _write_compose(task_dir, f"services:\n  main:\n{service_yaml}")

    if handed_on is None:
        with pytest.raises(ValueError, match="grant: host-namespaces"):
            harbor_to_compose_config(
                task, host_env_allow=frozenset({"UNSET_NETWORK_MODE"})
            )
    else:
        config = harbor_to_compose_config(
            task, host_env_allow=frozenset({"UNSET_NETWORK_MODE"})
        )
        assert config.services["main"].network_mode == handed_on


@pytest.mark.parametrize("network_mode", [5, ["$UNSET_NETWORK_MODE"]])
def test_network_mode_that_is_not_text_is_not_taken_as_replaced(
    tmp_path: Path, network_mode: object
):
    """Only a string holding a ``$`` is a value the converter replaces."""
    refusals = compose_refusals(
        {"services": {"main": {"network_mode": network_mode}}},
        tmp_path,
        no_network=True,
    )

    assert [refusal.grant for refusal in refusals] == ["host-namespaces"]


@pytest.mark.parametrize(
    "compose_yaml,dockerfile,refused",
    [
        # A build stored under a name of its own.
        ("  db:\n    build: ./sidecar\n    image: postgres:16\n", True, True),
        ("  main:\n    build: .\n    image: python:3.12\n", True, True),
        # ``main`` is built from the task's Dockerfile, so its image is the tag.
        ("  main:\n    image: python:3.12\n", True, True),
        ("  main:\n    image: hb__0000000000000000\n", True, True),
        # The task's own name, or a name that starts with it.
        ("  main:\n    image: ${MAIN_IMAGE_NAME}\n", True, False),
        (
            "  db:\n    build: ./sidecar\n    image: ${MAIN_IMAGE_NAME}-db\n",
            True,
            False,
        ),
        # No name of its own: the converter gives the build one.
        ("  db:\n    build: ./sidecar\n", True, False),
        # Nothing is built, so the image is one to pull.
        ("  db:\n    image: postgres:16\n", True, False),
        ("  main:\n    image: python:3.12\n", False, False),
    ],
)
def test_build_stored_under_another_name_needs_a_grant(
    task_dir: Path, compose_yaml: str, dockerfile: bool, refused: bool
):
    """A build may be tagged with the task's own image name and no other."""
    if not dockerfile:
        (task_dir / "environment" / "Dockerfile").unlink()
    task = _write_compose(task_dir, f"services:\n{compose_yaml}")

    if refused:
        with pytest.raises(ValueError, match="grant: image-tags") as raised:
            harbor_to_compose_config(task)
        # The name is the one the file wrote, so nothing was filled in.
        assert "fills it in" not in str(raised.value)
        harbor_to_compose_config(task, compose_allow=frozenset({"image-tags"}))
    else:
        harbor_to_compose_config(task)


def test_built_image_name_that_compose_would_finish_needs_a_grant(task_dir: Path):
    """A name that still holds a ``$`` is not known to stay the task's own."""
    task = _write_compose(
        task_dir,
        "services:\n  main:\n    build: .\n    image: ${MAIN_IMAGE_NAME}$SUFFIX\n",
    )

    with pytest.raises(ValueError, match="grant: image-tags"):
        harbor_to_compose_config(task, host_env_allow=frozenset({"SUFFIX"}))
    config = harbor_to_compose_config(
        task,
        compose_allow=frozenset({"image-tags"}),
        host_env_allow=frozenset({"SUFFIX"}),
    )

    assert (config.services["main"].image or "").endswith("$SUFFIX")


def test_relative_mounts_of_task_files_resolve_in_environment_dir(task_dir: Path):
    """A read-only mount of the task's own file reaches Inspect as an absolute path.

    Compose reads a relative source against the compose file's directory, and
    Inspect writes the generated file elsewhere.
    """
    environment = task_dir / "environment"
    task = _write_compose(
        task_dir,
        "services:\n"
        "  main:\n"
        "    volumes:\n"
        "      - ./setup.json:/setup.json:ro\n"
        "      - {type: bind, source: data, target: /data, read_only: true}\n"
        "      - cache:/cache\n"
        "      - ./way-down/../../../outside:/outside:ro\n"
        "volumes:\n"
        "  cache: {}\n",
    )

    # The last mount is anchored where the check judged it: outside the task.
    with pytest.raises(ValueError, match="way-down.*grant: host-binds"):
        harbor_to_compose_config(task)
    config = harbor_to_compose_config(task, compose_allow=frozenset({"host-binds"}))

    mounts = config.services["main"].volumes or []
    sources = [m if isinstance(m, str) else m.source for m in mounts]
    assert sources[:4] == [
        f"{environment / 'setup.json'}:/setup.json:ro",
        str(environment / "data"),
        "cache:/cache",
        f"{task_dir.parent / 'outside'}:/outside:ro",
    ]


def test_absolute_paths_are_handed_on_as_they_were_judged(task_dir: Path):
    """An absolute path is cleaned of ``..`` too, so a link before one cannot move it.

    ``${CONTEXT_DIR}/way-out/..`` is the environment directory when cleaned as
    text and the parent of the link's target when opened as written.
    """
    environment = task_dir / "environment"
    task = _write_compose(
        task_dir,
        "services:\n"
        "  main:\n"
        "    volumes:\n"
        "      - ${CONTEXT_DIR}/way-out/../setup.json:/setup.json:ro\n"
        "      - type: bind\n"
        "        source: ${CONTEXT_DIR}/way-out/../data\n"
        "        target: /data\n"
        "        read_only: true\n"
        "  db:\n"
        "    build:\n"
        "      context: ${CONTEXT_DIR}/way-out/../sidecar\n"
        "      dockerfile: ${CONTEXT_DIR}/way-out/../sidecar/Dockerfile\n"
        "  helper:\n"
        "    build:\n"
        "      context: ./sidecar\n"
        "      dockerfile: ../way-out/../Dockerfile\n",
    )

    config = harbor_to_compose_config(task)

    mounts = config.services["main"].volumes or []
    sources = [m if isinstance(m, str) else m.source for m in mounts]
    assert sources[:2] == [
        f"{environment / 'setup.json'}:/setup.json:ro",
        str(environment / "data"),
    ]
    sidecar = environment / "sidecar"
    build = config.services["db"].build
    assert isinstance(build, ComposeBuild) and build.context == str(sidecar)
    assert build.dockerfile == str(sidecar / "Dockerfile")
    helper = config.services["helper"].build
    assert isinstance(helper, ComposeBuild)
    assert helper.dockerfile == os.path.normpath("../Dockerfile")


@pytest.mark.parametrize(
    "source,on_windows",
    [
        (r"C:\data", True),
        ("C:/data", True),
        ("c:/", True),
        # Compose joins these to its own project directory.
        ("C:data", False),
        ("C:", False),
        (r"\\server\share", False),
        ("//./pipe/docker_engine", False),
        ("\u00e9:/data", False),
        ("/data", False),
        ("./data", False),
        ("data", False),
        ("", False),
    ],
)
def test_drive_path_is_one_the_check_can_follow_on_a_windows_host_only(
    source: str, on_windows: bool
):
    """A drive letter and a path from its root, and nowhere but on Windows."""
    assert is_drive_path(source) is (on_windows and ON_WINDOWS)


@pytest.mark.parametrize(
    "source,expected",
    [
        ("/var/run/docker.sock", {"docker-socket"}),
        ("/run/docker.sock", {"docker-socket"}),
        ("/srv/docker.sock", {"docker-socket"}),
        ("/var/run", NOT_FOLLOWED),
        ("/", NOT_FOLLOWED),
        ("//var/run", NOT_FOLLOWED),
        ("/tmp/../var/run/", NOT_FOLLOWED),
        ("/var/run/../run/docker.sock", {"docker-socket"}),
        ("/var/run/other", {"host-binds"}),
        ("/tmp/data", {"host-binds"}),
        ("/c/Users/someone/task/environment/data", {"host-binds"}),
        # A backslash may be a separator or part of a name.
        (r"/var\run", NOT_FOLLOWED),
        (r"/tmp/data\..\..\var\run", NOT_FOLLOWED),
    ],
)
def test_source_handed_to_docker_as_written_is_judged_by_its_text(
    source: str, expected: set[str]
):
    """The Docker socket and what holds it, or else a path outside the task."""
    assert set(compose_policy._docker_host_path_grants(source)) == expected


@pytest.mark.parametrize(
    "source,on_windows",
    [
        ("/data", True),
        ("//./pipe/docker_engine", True),
        ("C:/data", False),
        (r"\data", False),
        ("./data", False),
        ("data", False),
        ("", False),
    ],
)
def test_source_that_starts_with_a_slash_is_dockers_on_a_windows_host_only(
    source: str, on_windows: bool
):
    """On another host a source that starts with ``/`` is a path of the host's own."""
    assert is_docker_host_path(source) is (on_windows and ON_WINDOWS)


@pytest.mark.parametrize(
    "path,on_windows",
    [
        ("/srv/db", "srv/db"),
        (r"\srv\db", r"srv\db"),
        ("/", ""),
        ("C:/srv/db", "C:/srv/db"),
        ("//server/share/db", "//server/share/db"),
        ("./db", "./db"),
        ("db", "db"),
    ],
)
def test_build_path_with_a_root_and_no_drive_is_relative_on_a_windows_host(
    path: str, on_windows: str
):
    """Compose joins such a path to its project directory there, and only there."""
    assert build_path_on_this_host(path) == (on_windows if ON_WINDOWS else path)


def test_source_that_starts_with_a_slash_is_handed_on_without_a_drive(task_dir: Path):
    """Cleaned as text and otherwise as written, on a Windows host too."""
    task = _write_compose(
        task_dir,
        "services:\n"
        "  main:\n"
        "    volumes:\n"
        "      - /var/run/docker.sock:/var/run/docker.sock\n"
        "      - /tmp/../srv/data:/data:ro\n"
        "      - {type: bind, source: /srv//cache, target: /cache}\n",
    )

    config = harbor_to_compose_config(
        task, compose_allow=frozenset({"docker-socket", "host-binds"})
    )

    mounts = config.services["main"].volumes or []
    assert [m if isinstance(m, str) else m.source for m in mounts][:3] == [
        "/var/run/docker.sock:/var/run/docker.sock",
        "/srv/data:/data:ro",
        "/srv/cache",
    ]


def test_source_with_a_slash_and_a_backslash_is_handed_on_as_it_was_judged(
    task_dir: Path,
):
    """On a Windows host it is judged as written, so it is handed on as written."""
    source = "/srv/../tmp\\x"
    task = _write_compose(
        task_dir,
        "services:\n"
        "  main:\n"
        "    volumes:\n"
        f"      - '{source}:/x'\n"
        f"      - {{type: bind, source: '{source}', target: /y}}\n",
    )

    if ON_WINDOWS:
        with pytest.raises(ValueError, match="docker-socket"):
            harbor_to_compose_config(task, compose_allow=frozenset({"host-binds"}))
    config = harbor_to_compose_config(
        task, compose_allow=frozenset({"docker-socket", "host-binds"})
    )

    # Another host reads the backslash as part of a file name, and cleans the path.
    handed_on = source if ON_WINDOWS else "/tmp\\x"
    mounts = config.services["main"].volumes or []
    assert [m if isinstance(m, str) else m.source for m in mounts][:2] == [
        f"{handed_on}:/x",
        handed_on,
    ]


@pytest.mark.parametrize(
    "mount,source,target",
    [
        ("data:/logs/agent:ro", "data", "/logs/agent"),
        ("/etc:/logs/agent", "/etc", "/logs/agent"),
        (r"C:\task\data:/logs/agent", r"C:\task\data", "/logs/agent"),
        ("C:/task/data:/logs/agent:ro", "C:/task/data", "/logs/agent"),
        # One field is a container path, with a letter and ``:`` in it or not.
        ("/logs/agent", None, "/logs/agent"),
        ("v:/logs/agent", None, "v:/logs/agent"),
        # Two letters are a volume name.
        ("vv:/logs/agent", "vv", "/logs/agent"),
    ],
)
def test_short_form_mount_is_split_as_compose_splits_it(
    mount: str, source: str | None, target: str
):
    """A letter and the ``:`` after it stay together, on every host."""
    assert converters._mount_source(mount) == source
    assert str(converters._mount_target(mount)) == target


@pytest.mark.skipif(not ON_WINDOWS, reason="a drive path is followed on Windows")
def test_drive_path_is_cleaned_before_it_is_handed_on(task_dir: Path):
    """A short-form source with a drive letter is handed on as it was judged."""
    environment = task_dir / "environment"
    task = _write_compose(
        task_dir,
        "services:\n"
        "  main:\n"
        "    volumes:\n"
        "      - ${CONTEXT_DIR}/way-out/../data:/data:ro\n"
        "      - ${CONTEXT_DIR}/way-out:/outside:ro\n",
    )

    with pytest.raises(ValueError, match="host-binds"):
        harbor_to_compose_config(task)
    config = harbor_to_compose_config(task, compose_allow=frozenset({"host-binds"}))

    assert (config.services["main"].volumes or [])[:2] == [
        f"{environment / 'data'}:/data:ro",
        f"{environment / 'way-out'}:/outside:ro",
    ]


def test_paths_only_compose_can_finish_are_handed_on_as_written(task_dir: Path):
    """A granted path that starts with ``~`` or still holds a ``$`` is not anchored.

    Anchored, it would name a path under ``environment/`` and not the one the
    grant was given for.
    """
    mounts_written = [
        "./$UNSET_DIR/../x:/x1",
        "/srv/$UNSET_DIR/../x:/x2",
        "~/data/../x:/x3",
        "$UNSET_DIR/../x",
        "~/data/../x",
    ]
    task = _write_compose(
        task_dir,
        "services:\n"
        "  main:\n"
        "    volumes:\n"
        f"      - '{mounts_written[0]}'\n"
        f"      - '{mounts_written[1]}'\n"
        f"      - '{mounts_written[2]}'\n"
        f"      - {{type: bind, source: '{mounts_written[3]}', target: /x4}}\n"
        f"      - {{type: bind, source: '{mounts_written[4]}', target: /x5}}\n"
        "  db:\n"
        "    build:\n"
        "      context: ./sidecar\n"
        "      dockerfile: ./$UNSET_NAME/../Dockerfile\n"
        "  helper:\n"
        "    build:\n"
        "      context: ./sidecar\n"
        "      dockerfile: ~/files/../Dockerfile\n",
    )

    config = harbor_to_compose_config(
        task,
        compose_allow=frozenset({"host-binds", "docker-socket"}),
        host_env_allow=frozenset({"UNSET_DIR", "UNSET_NAME"}),
    )

    mounts = config.services["main"].volumes or []
    sources = [m if isinstance(m, str) else m.source for m in mounts]
    assert sources[:5] == mounts_written
    dockerfiles = [
        build.dockerfile
        for build in (config.services["db"].build, config.services["helper"].build)
        if isinstance(build, ComposeBuild)
    ]
    assert dockerfiles == ["./$UNSET_NAME/../Dockerfile", "~/files/../Dockerfile"]


ALL_USED = "compose_allow allows everything, and its docker-compose.yaml uses: "


@pytest.mark.parametrize(
    "service_yaml,allow,used",
    [
        (
            "privileged: true\n    cap_add: [NET_ADMIN]",
            "all",
            "capabilities, privileged",
        ),
        # Naming each grant is the same as ``all``.
        ("privileged: true", ",".join(COMPOSE_GRANTS), "privileged"),
        ("privileged: true", "privileged", None),
        # All but one: the person named what they gave.
        ("privileged: true", ",".join(sorted(COMPOSE_GRANTS)[1:]), None),
        ("cap_add: [CHOWN]", "all", None),
        # A build stored under a name of the file's own is one of the uses,
        # and one stored under the task's own name is not.
        ("build: .\n    image: example:1", "all", "image-tags"),
        ("build: .\n    image: ${MAIN_IMAGE_NAME}", "all", None),
    ],
)
def test_all_gives_every_grant_and_says_which_a_task_used(
    task_dir: Path,
    caplog: pytest.LogCaptureFixture,
    service_yaml: str,
    allow: str,
    used: str | None,
):
    """With every grant given, the log names the task and the grants it used."""
    task = _write_compose(task_dir, f"services:\n  main:\n    {service_yaml}\n")

    with caplog.at_level("WARNING", logger="inspect_harbor._harbor.compose_policy"):
        harbor_to_compose_config(task, compose_allow=parse_compose_allow(allow))

    said = [record.getMessage() for record in caplog.records]
    assert said == ([f"'harbor-test/overlay-task': {ALL_USED}{used}."] if used else [])


def test_all_does_not_allow_a_key_that_has_no_grant(task_dir: Path):
    """``all`` is every grant, and a key without one stays refused."""
    task = _write_compose(task_dir, "services:\n  main:\n    pid: host\n")

    with pytest.raises(ValueError, match="not supported, no grant") as raised:
        harbor_to_compose_config(task, compose_allow=parse_compose_allow("all"))

    assert "pass compose_allow" not in str(raised.value)


def test_harbor_task_parameter_grants_access(task_dir: Path):
    """``compose_allow`` on the task is what lets a refused task load."""
    _write_compose(task_dir, "services:\n  main:\n    cap_add: [NET_ADMIN]\n")

    with pytest.raises(ValueError, match="compose_allow=capabilities"):
        harbor(path=task_dir)

    assert len(harbor(path=task_dir, compose_allow="capabilities").dataset) == 1
    assert len(harbor(path=task_dir, compose_allow="all").dataset) == 1
    with pytest.raises(ValueError, match="unknown grant"):
        harbor(path=task_dir, compose_allow="net-admin")


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(
            "${X:+",
            marks=pytest.mark.skipif(
                ON_WINDOWS, reason="a Windows file name cannot hold a ':'"
            ),
        ),
        "pkg.$on.1",
        "a$",
        "a$$b",
    ],
)
@pytest.mark.parametrize(
    "service_yaml",
    [
        None,
        "{}",
        "build: ./}../outside",
        "{image: a, volumes: ['./}../outside:/m:ro']}",
        "{image: a, volumes: [{type: bind, source: './}../outside', target: /m,"
        " read_only: true}]}",
    ],
)
def test_task_directory_whose_path_holds_a_dollar_does_not_load(
    tmp_path: Path, name: str, service_yaml: str | None
) -> None:
    """The path goes into the config, where Compose would expand it."""
    task = tmp_path / name
    shutil.copytree(OVERLAY_TASK, task)
    compose = task / "environment" / "docker-compose.yaml"
    if service_yaml is None:
        compose.unlink()
    else:
        compose.write_text(
            yaml.safe_dump({"services": {"main": yaml.safe_load(service_yaml)}}),
            encoding="utf-8",
        )
    with pytest.raises(ValueError, match=r"must not contain '\$'"):
        harbor_to_compose_config(HarborTask(task), compose_allow=frozenset(["all"]))


def test_single_service_config_refuses_a_dollar_in_the_build_directory(
    tmp_path: Path,
) -> None:
    """The config built without a compose file is held to the same rule."""
    with pytest.raises(ValueError, match=r"must not contain '\$'"):
        converters.environment_compose_config(
            tmp_path / "a$b", EnvironmentConfig(), lambda: "tag", network="none"
        )


@pytest.mark.parametrize(
    "service_yaml", ["build: ./sub", "{image: a, volumes: ['./sub:/m:ro']}"]
)
@pytest.mark.parametrize("name,expected", [("a$b", {"host-binds"}), ("ab", set())])
def test_path_under_a_directory_with_a_dollar_is_not_inside_the_task(
    tmp_path: Path, service_yaml: str, name: str, expected: set[str]
) -> None:
    """The policy judges the whole path that is handed on, not only the task's part."""
    (tmp_path / name / "sub").mkdir(parents=True)
    compose = yaml.safe_dump({"services": {"main": yaml.safe_load(service_yaml)}})
    assert _grants(compose, tmp_path / name) == expected


@pytest.mark.skipif(ON_WINDOWS, reason="a Windows file name cannot hold a ':'")
@pytest.mark.parametrize(
    "mount",
    [
        "./data:/m",
        "./data:/m:ro",
        "${CONTEXT_DIR}/data:/m",
        "${CONTEXT_DIR}/../environment/data:/m:ro",
        "./${HOST_VALUE}:/m:ro",
    ],
)
@pytest.mark.parametrize("allow", [set(), {"host-binds", "image-tags"}])
def test_short_form_mount_under_a_directory_with_a_colon_does_not_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mount: str, allow: set[str]
) -> None:
    """Compose would split the mount at the directory's own ``:``.

    No grant helps, so the error is the same without one and names none.
    """
    monkeypatch.setenv("HOST_VALUE", "value-from-the-host")
    task = tmp_path / "a:"
    shutil.copytree(OVERLAY_TASK, task)
    (task / "environment" / "data").mkdir()
    compose = yaml.safe_dump({"services": {"main": {"image": "a", "volumes": [mount]}}})
    with pytest.raises(ValueError, match="overlay-task.*short-form mount") as refused:
        harbor_to_compose_config(
            _write_compose(task, compose),
            compose_allow=frozenset(allow),
            host_env_allow=frozenset({"HOST_VALUE"}),
        )
    assert "value-from-the-host" not in str(refused.value)
    assert "grant" not in str(refused.value)
    config = harbor_to_compose_config(
        _write_compose(task, "services: {main: {build: ./data}}")
    )
    assert config.services["main"].build == str(task / "environment" / "data")


_UP = "%{ if true }..%{ endif }"
_COMPOSED, _DECOMPOSED = "\u00e9", "e\u0301"
# Names Docker's build keeps, in several languages.
_KEPT = [
    _COMPOSED,
    "\u65e5\u672c\u8a9e",
    "\ud55c\uae00" * 20,
    "\u0939\u093f\u0928\u094d\u0926\u0940",
    "\u0e02\u0e49\u0e2d\u0e21\u0e39\u0e25",
    "x" + "\u0301" * 30,
]
# Names it rewrites, or that are of a kind it is not known to keep.
_NOT_KEPT = [
    "a%{b",
    _DECOMPOSED,
    "x" + "\u0301" * 31,
    _COMPOSED + "\u0301" * 30,
    "x" + "\u102e" * 31,
    "x" + "\u1161" * 31,
    "x" + "\u3133" * 31,
    "\U00011f01\u0301",
    "\u1099\U000110ba",
    "\u1099\u0334\U000110ba",
    "\U0001f916",
    "\u0378",
    "\ue000",
]
_ANOTHER_PATH = r"could read it as another path \(grant: host-binds\)"


@pytest.mark.parametrize(
    "build",
    [
        f"./{_UP}/{_UP}/outside",
        "./%%{x",
        "./${HOST_VALUE}",
        {"context": f"./{_UP}"},
        {"context": ".", "dockerfile": f"{_UP}/Dockerfile"},
        "./e\u0301",
        {"context": ".", "dockerfile": "e\u0301"},
        {"context": "./e\u0301", "dockerfile": "../D"},
        {"context": ".", "dockerfile": "../environment/e\u0301/D"},
        "./a\tb",
        *(f"./{name}" for name in _NOT_KEPT),
    ],
)
def test_build_path_that_docker_may_read_as_another_needs_a_grant(
    task_dir: Path, monkeypatch: pytest.MonkeyPatch, build: object
) -> None:
    """The build opens the path Bake makes of it, not the one that was judged."""
    monkeypatch.setenv("HOST_VALUE", "%{value-from-the-host")
    host_env = frozenset({"HOST_VALUE"})
    compose = yaml.safe_dump({"services": {"main": {"build": build}}})
    task = _write_compose(task_dir, compose)
    with pytest.raises(ValueError, match=_ANOTHER_PATH) as refused:
        harbor_to_compose_config(task, host_env_allow=host_env)
    assert "value-from-the-host" not in str(refused.value)
    assert harbor_to_compose_config(
        task, compose_allow=frozenset(["host-binds"]), host_env_allow=host_env
    )


@pytest.mark.parametrize(
    "name",
    [
        "%{x",
        "${x",
        "e\u0301",
        pytest.param(
            "\udcff",  # the byte 0xff
            marks=pytest.mark.skipif(
                sys.platform != "linux", reason="needs file names of any bytes"
            ),
        ),
    ],
)
@pytest.mark.parametrize(
    "build",
    ["./link", {"context": ".", "dockerfile": "link/D"}, None],
    ids=["context", "dockerfile", "environment"],
)
def test_link_to_a_directory_that_docker_would_read_as_another_is_refused(
    task_dir: Path, name: str, build: object
) -> None:
    """Compose hands the build the real path of the directory of a Dockerfile."""
    environment = task_dir / "environment"
    if build is None:
        environment.rename(task_dir / name)
        environment.symlink_to(task_dir / name)
        (environment / "docker-compose.yaml").unlink(missing_ok=True)
        task = HarborTask(task_dir)
    else:
        (environment / name).mkdir()
        # The file is a link to a plain name, so only its directory shows it.
        (environment / "file").write_text("FROM scratch\n", encoding="utf-8")
        (environment / name / "D").symlink_to(environment / "file")
        (environment / "link").symlink_to(environment / name)
        compose = yaml.safe_dump({"services": {"main": {"build": build}}})
        task = _write_compose(task_dir, compose)
    with pytest.raises(ValueError, match="as another path"):
        harbor_to_compose_config(task)


def test_link_to_a_plain_directory_of_the_task_can_be_built(task_dir: Path) -> None:
    """A symlink is no reason to refuse a build."""
    environment = task_dir / "environment"
    (environment / "link").symlink_to(environment / "data")
    compose = yaml.safe_dump({"services": {"main": {"build": "./link"}}})
    config = harbor_to_compose_config(_write_compose(task_dir, compose))
    assert config.services["main"].build == str(environment / "link")


@pytest.mark.parametrize("name", ["a%b", "a{b", "a b", "%", "~a", *_KEPT])
def test_build_path_that_docker_reads_as_written_loads(
    task_dir: Path, name: str
) -> None:
    """Names in several languages need no grant."""
    compose = yaml.safe_dump({"services": {"main": {"build": f"./{name}"}}})
    config = harbor_to_compose_config(_write_compose(task_dir, compose))
    assert config.services["main"].build == str(task_dir / "environment" / name)


@pytest.mark.parametrize(
    "name,loads",
    [
        *((name, True) for name in _KEPT),
        *((name, False) for name in _NOT_KEPT),
        pytest.param(
            "\udcff",  # the byte 0xff
            False,
            marks=pytest.mark.skipif(
                sys.platform != "linux", reason="needs file names of any bytes"
            ),
        ),
    ],
)
def test_name_of_a_task_directory_is_one_docker_keeps(
    tmp_path: Path, name: str, loads: bool
) -> None:
    """In a dataset the task's author chose it, and a sibling may have the other name."""
    task = tmp_path / name
    shutil.copytree(OVERLAY_TASK, task)
    harbor_task = _write_compose(task, "services: {main: {build: .}}")
    if loads:
        assert harbor_to_compose_config(harbor_task)
        return
    for allow in (frozenset[str](), parse_compose_allow("all")):
        with pytest.raises(ValueError, match="this directory's path"):
            harbor_to_compose_config(harbor_task, compose_allow=allow)
    prebuilt = _write_compose(task, "services: {main: {image: 'a@sha256:0'}}")
    assert harbor_to_compose_config(prebuilt)


def test_task_that_a_dataset_links_to_is_judged_by_its_whole_path(
    tmp_path: Path,
) -> None:
    """The dataset's author chose the names above it, and a sibling may lead outside."""
    dataset = tmp_path / "dataset"
    task = dataset / "more" / _DECOMPOSED / "task"
    shutil.copytree(OVERLAY_TASK, task)
    _write_compose(task, "services: {main: {build: .}}")
    (dataset / "task").symlink_to(task)
    (loaded,) = load_harbor_tasks(path=dataset)
    for allow in (frozenset[str](), parse_compose_allow("all")):
        with pytest.raises(ValueError, match="this directory's path"):
            harbor_to_compose_config(loaded, compose_allow=allow)


def test_task_directory_is_judged_when_a_build_enters_it_through_a_link(
    tmp_path: Path,
) -> None:
    """The Dockerfile's real path is in the task, though no path as written is."""
    task = tmp_path / "a%{b"
    shutil.copytree(OVERLAY_TASK, task)
    (tmp_path / "ln").symlink_to(task / "environment")
    harbor_task = _write_compose(task, "services: {main: {build: ../../ln}}")
    with pytest.raises(ValueError, match="this directory's path"):
        harbor_to_compose_config(harbor_task)


@pytest.mark.parametrize(
    "build",
    [
        {"context": "~", "dockerfile": ".."},
        {"context": "${NOPE}", "dockerfile": ".."},
        {"context": "git@x", "dockerfile": ".."},
        "a\0b",
        "\ud83d",
    ],
)
def test_build_path_that_cannot_be_followed_gets_the_policys_refusal(
    task_dir: Path, build: object
) -> None:
    """The error names the task and the grant."""
    host_env = frozenset({"NOPE"})
    compose = yaml.safe_dump({"services": {"main": {"build": build}}})
    task = _write_compose(task_dir, compose)
    with pytest.raises(ValueError, match=r"task.*host-binds"):
        harbor_to_compose_config(task, host_env_allow=host_env)
    assert harbor_to_compose_config(
        task, compose_allow=frozenset(["host-binds"]), host_env_allow=host_env
    )


@pytest.mark.parametrize(
    "build",
    [
        {"context": ".", "dockerfile": "link/D$$"},
        {"context": ".", "dockerfile": "link${X-}/D"},
        {"context": ".", "dockerfile": "${X-link}/D"},
        {"context": ".", "dockerfile": "%${X-}{ if true }..%${X-}{ endif }/D"},
        {"context": ".", "dockerfile": "$${x/D"},
        {"context": "./$${x}", "dockerfile": "../D"},
        "./link/$$b",
    ],
)
def test_build_path_with_a_dollar_left_needs_the_grant(
    task_dir: Path, build: object
) -> None:
    """Compose fills it in later, so where it leads is not known at load."""
    environment = task_dir / "environment"
    (environment / "%{x").mkdir()
    (environment / "link").symlink_to(environment / "%{x")
    host_env = frozenset({"X"})
    compose = yaml.safe_dump({"services": {"main": {"build": build}}})
    task = _write_compose(task_dir, compose)
    with pytest.raises(ValueError, match="host-binds"):
        harbor_to_compose_config(task, host_env_allow=host_env)
    assert harbor_to_compose_config(
        task, compose_allow=frozenset(["host-binds"]), host_env_allow=host_env
    )


@pytest.mark.parametrize("name,loads", [("plain", True), (_DECOMPOSED, False)])
@pytest.mark.parametrize("build", [None, ".", "../{name}/sub"])
def test_environment_that_links_to_a_name_in_the_task(
    task_dir: Path, name: str, loads: bool, build: str | None
) -> None:
    """The task chose that name, so it is held to the rule, with any grant."""
    environment = task_dir / "environment"
    environment.rename(task_dir / name)
    environment.symlink_to(task_dir / name)
    main = {} if build is None else {"build": build.format(name=name)}
    task = _write_compose(task_dir, yaml.safe_dump({"services": {"main": main}}))
    (environment / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    if loads:
        assert harbor_to_compose_config(task)
        return
    for allow in (frozenset[str](), parse_compose_allow("all")):
        with pytest.raises(ValueError, match="this directory's path"):
            harbor_to_compose_config(task, compose_allow=allow)


@pytest.mark.parametrize(
    "where,leads_to,loads",
    [
        ("\U0001f916", "b", False),
        ("a", _COMPOSED, True),
        ("a%{b", "b", False),
        ("a", "a%{b", False),
        ("a", "${b", False),
    ],
)
def test_both_paths_of_a_linked_environment_are_judged(
    tmp_path: Path, where: str, leads_to: str, loads: bool
) -> None:
    """Docker's build gets the link for a context, and where it leads for a Dockerfile."""
    task = tmp_path / where / "task"
    shutil.copytree(OVERLAY_TASK, task)
    (tmp_path / leads_to).mkdir()
    (task / "environment").rename(tmp_path / leads_to / "shared")
    (task / "environment").symlink_to(tmp_path / leads_to / "shared")
    harbor_task = _write_compose(task, "services: {main: {build: .}}")
    if loads:
        assert harbor_to_compose_config(harbor_task)
    else:
        with pytest.raises(ValueError, match="this directory's path") as refused:
            harbor_to_compose_config(harbor_task)
        name = leads_to if where == "a" else where
        # The message quotes the path, so a Windows separator is doubled in it.
        assert f"/{name}/" in str(refused.value).replace("\\\\", "/")


@pytest.mark.parametrize(
    "start,build,loads",
    [
        ("outside", "https://example.invalid/r.git", True),
        ("outside", "git@example.invalid:r.git", True),
        ("outside", "~/ctx", True),
        ("outside", "$$x/ctx", True),
        ("outside", "$$x/../a%{b/task/environment", False),
        ("a%{b/task/environment", "https://example.invalid/r.git", False),
        ("a%{b/task/environment", "git@example.invalid:r.git", False),
        ("a%{b/task/environment", "~/ctx", False),
        ("a%{b/task/environment", "$$x/ctx", False),
    ],
)
def test_context_left_as_written_is_followed_from_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: str, build: str, loads: bool
) -> None:
    """Inspect's Docker provider reads it there, so it can lead into the task."""
    task = tmp_path / "a%{b" / "task"
    shutil.copytree(OVERLAY_TASK, task)
    monkeypatch.chdir(tmp_path if start == "outside" else tmp_path / start)
    services = {"main": {"image": "a@sha256:0"}, "other": {"build": build}}
    harbor_task = _write_compose(task, yaml.safe_dump({"services": services}))
    allow = frozenset(["host-binds"])
    if loads:
        assert harbor_to_compose_config(harbor_task, compose_allow=allow)
    else:
        with pytest.raises(ValueError, match="this directory's path"):
            harbor_to_compose_config(harbor_task, compose_allow=allow)


@pytest.mark.parametrize(
    "name,expected", [("ln", set()), (_DECOMPOSED, {"host-binds"})]
)
def test_build_path_that_enters_the_task_through_a_link_is_judged_whole(
    task_dir: Path, name: str, expected: set[str]
) -> None:
    """The link is outside the task, so all of its path is held to the rule."""
    (task_dir.parent / name).symlink_to(task_dir / "environment")
    compose = yaml.safe_dump({"services": {"main": {"build": f"../../{name}"}}})
    assert _grants(compose, task_dir / "environment") == expected


@pytest.mark.parametrize("build", ["../../link", "../link", "/${CONTEXT_DIR}"])
def test_task_directory_is_judged_when_a_build_enters_it_by_another_path(
    tmp_path: Path, build: str
) -> None:
    """The build is judged by where it leads, not by how it is written."""
    task = tmp_path / _DECOMPOSED
    shutil.copytree(OVERLAY_TASK, task)
    for link in (tmp_path / "link", task / "link"):
        link.symlink_to(task / "environment")
    compose = yaml.safe_dump({"services": {"main": {"build": build}}})
    harbor_task = _write_compose(task, compose)
    with pytest.raises(ValueError, match="this directory's path"):
        harbor_to_compose_config(harbor_task)


@pytest.mark.parametrize(
    "build,loads",
    [
        ({"context": "{outside}"}, True),
        ({"context": "{outside}", "dockerfile": "D"}, True),
        ({"context": "{outside}", "dockerfile": "${CONTEXT_DIR}/Dockerfile"}, False),
        ({"context": ".", "dockerfile": "{outside}/D"}, False),
    ],
)
def test_task_directory_is_judged_when_a_build_reads_any_part_of_it(
    tmp_path: Path, build: dict[str, str], loads: bool
) -> None:
    """The context or the Dockerfile alone puts the directory in the build."""
    task = tmp_path / "a%{b" / "task"
    shutil.copytree(OVERLAY_TASK, task)
    outside = str(tmp_path / "outside")
    build = {key: path.replace("{outside}", outside) for key, path in build.items()}
    compose = yaml.safe_dump({"services": {"main": {"build": build}}})
    harbor_task = _write_compose(task, compose)
    allow = frozenset(["host-binds"])
    if loads:
        assert harbor_to_compose_config(harbor_task, compose_allow=allow)
    else:
        with pytest.raises(ValueError, match="this directory's path"):
            harbor_to_compose_config(harbor_task, compose_allow=allow)


def test_task_directory_is_judged_when_a_context_names_where_environment_leads(
    tmp_path: Path,
) -> None:
    """The context is in the task by another path than ``environment/``."""
    task = tmp_path / "a%{b" / "task"
    shutil.copytree(OVERLAY_TASK, task)
    (task / "environment").rename(tmp_path / "a%{b" / "shared")
    (task / "environment").symlink_to(tmp_path / "a%{b" / "shared")
    harbor_task = _write_compose(task, "services: {main: {build: ../../shared/sub}}")
    with pytest.raises(ValueError, match="this directory's path"):
        harbor_to_compose_config(harbor_task)


def test_directory_that_environment_leads_to_is_the_tasks(
    task_dir: Path, tmp_path: Path
) -> None:
    """Names in it are held to the rule for names inside the task."""
    shared = tmp_path / _COMPOSED / "shared"
    shared.parent.mkdir()
    environment = task_dir / "environment"
    environment.rename(shared)
    environment.symlink_to(shared)
    (shared / _DECOMPOSED).mkdir()
    (shared / "plain").mkdir()
    (shared / "link").symlink_to(shared / _DECOMPOSED)

    def convert(dockerfile: str) -> object:
        build = {"context": ".", "dockerfile": dockerfile}
        compose = yaml.safe_dump({"services": {"main": {"build": build}}})
        return harbor_to_compose_config(_write_compose(task_dir, compose))

    assert convert("plain/D")
    with pytest.raises(ValueError, match="as another path"):
        convert("link/D")


def test_link_before_a_missing_directory_is_judged_as_written(
    task_dir: Path,
) -> None:
    """Compose does not follow a path that is not there."""
    environment = task_dir / "environment"
    (environment / _DECOMPOSED).symlink_to(environment / "data")
    build = {"context": ".", "dockerfile": f"{_DECOMPOSED}/missing/D"}
    compose = yaml.safe_dump({"services": {"main": {"build": build}}})
    with pytest.raises(ValueError, match="as another path"):
        harbor_to_compose_config(_write_compose(task_dir, compose))


def test_dockerfile_may_be_a_link_to_a_file_of_any_name(task_dir: Path) -> None:
    """Docker's build gets the name of the link, not of the file."""
    environment = task_dir / "environment"
    (environment / _DECOMPOSED).write_text("FROM scratch\n", encoding="utf-8")
    (environment / "D").symlink_to(environment / _DECOMPOSED)
    build = {"context": ".", "dockerfile": "D"}
    compose = yaml.safe_dump({"services": {"main": {"build": build}}})
    assert harbor_to_compose_config(_write_compose(task_dir, compose))

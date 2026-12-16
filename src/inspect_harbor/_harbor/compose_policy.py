"""What a task's compose file may ask of the machine it runs on.

A Harbor task ships its own ``environment/docker-compose.yaml``. Most of what
such a file says stays inside the task's own containers, and the converter
passes it on. Some keys reach further: they give a container the machine's
devices, its network, its Docker socket, or files outside the task. Those
stop the task at load unless the person running the eval allowed them with
the ``compose_allow`` task parameter, one named grant per kind of access. A
task cannot grant itself anything.

Design notes:

- The check reads the mapping after the converter's variable substitution, so
  it judges what Docker would receive: ``network_mode: ${NETWORK_MODE:-bridge}``
  is ``bridge`` unless the host sets the variable. A value that still holds a
  ``$`` afterwards (a form only Compose expands) is not known here and never
  passes as the harmless one. A variable set in the host environment is not
  a grant. Such a value is judged as ``none`` where it is never handed on:
  in a task with ``network_mode = "no-network"`` the converter replaces a
  ``network_mode`` it could not resolve with ``none``, on a service without
  ``networks``.
- A mount is inside the task when its resolved source is under the task's
  ``environment/`` directory. Read-only mounts of the task's own files need
  no grant; writable ones do, and so does anything outside the task.
- ``network_mode`` may be ``bridge``, ``none``, ``default`` or
  ``service:<name>`` for a service the file declares or for ``main``, which
  the converter adds to a file without one. Those stay inside the compose
  project. Any other value names something on the machine: its own
  network, a container or a network of another project.
- A path is judged as the converter hands it on: made absolute against the
  environment directory, cleaned of ``..`` without looking at the disk, then
  followed through symlinks. The converter emits that same cleaned string
  for relative and absolute paths alike, so what is judged is what Docker
  opens. Following symlinks first would call ``./link/../..`` inside the
  task.
- Booleans are read as Inspect's compose model reads them, so ``privileged:
  "yes"`` is privileged.
- A GPU request under ``deploy`` (``driver: nvidia`` or none, capabilities of
  a GPU) needs no grant, like ``gpus`` in ``task.toml``. Any other device
  reservation is a device.
- Keys that Inspect's compose model does not accept (``secrets``, ``configs``,
  ``extends``, host ``pid`` and others) cannot be granted: the task would stop
  at the model anyway. They are reported here so the error names the task,
  the service and the key.
- A refusal quotes the file as it was written, before substitution, so an
  error never carries a value the host or task environment filled in.
- ``sysctls`` and ``extra_hosts`` are not checked. Docker only applies
  sysctls scoped to the container, and ``host-gateway`` names an address the
  container can already reach.
- The check is the same for every task source and sandbox provider.
"""

import json
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError

# One grant per kind of access; ``compose_allow`` takes these names.
COMPOSE_GRANTS: dict[str, str] = {
    "privileged": "`privileged: true`",
    "docker-socket": "a mount of the Docker socket",
    "devices": "`devices`, and device reservations other than a GPU request",
    "capabilities": "`cap_add` beyond the capabilities Docker grants by default",
    "security-opt": "a `security_opt` that loosens the container's confinement",
    "runtime": "`runtime`",
    "host-namespaces": (
        "a `network_mode` other than `bridge`, `none`, `default` or a service "
        "of the same file, and a `cgroup` other than `private`"
    ),
    "host-binds": (
        "mounts of paths outside the task, writable mounts of the task's own "
        "files, `env_file`, and build inputs outside the task"
    ),
    "external-resources": "external networks and volumes, and published `ports`",
    "image-tags": "a built image stored under a name that is not the task's own",
}

# Capabilities a container has without asking (Docker's default set).
_DEFAULT_CAPABILITIES = frozenset(
    {
        "AUDIT_WRITE",
        "CHOWN",
        "DAC_OVERRIDE",
        "FOWNER",
        "FSETID",
        "KILL",
        "MKNOD",
        "NET_BIND_SERVICE",
        "NET_RAW",
        "SETFCAP",
        "SETGID",
        "SETPCAP",
        "SETUID",
        "SYS_CHROOT",
    }
)

# Keys Inspect's compose model does not accept, by where they appear.
_UNSUPPORTED_TOP_LEVEL = ("secrets", "configs", "include")
_UNSUPPORTED_SERVICE = (
    "secrets",
    "configs",
    "extends",
    "pid",
    "ipc",
    "uts",
    "userns_mode",
    "cgroup_parent",
    "device_cgroup_rules",
    "volumes_from",
    "volume_driver",
)
_UNSUPPORTED_BUILD = ("secrets", "ssh", "additional_contexts", "network")

# Mount types whose source is not a path on the machine.
_SELF_CONTAINED_MOUNT_TYPES = frozenset({"volume", "tmpfs", "image"})
_PRIVATE_PROPAGATION = frozenset({"private", "rprivate"})
_SHORT_PROPAGATION = frozenset(
    {"shared", "slave", "rshared", "rslave"}
)  # short-form options other than the private modes
_INSIDE_NETWORK_MODES = frozenset({"", "bridge", "none", "default"})
# What a GPU request may say (the NVIDIA runtime's capability names).
_GPU_CAPABILITIES = frozenset({"gpu", "nvidia", "compute", "utility"})
_BOOL = TypeAdapter(bool)
# Added to a quoted value that substitution changed.
_FILLED_IN = ", as the environment fills it in"
_DOCKER_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
# Build contexts Docker fetches; anything else is read as a path.
_REMOTE_CONTEXT_PREFIXES = ("https://", "http://", "git://", "ssh://", "git@")
# Harbor's agent service, which the converter adds to a file without one.
_MAIN_SERVICE = "main"


@dataclass(frozen=True)
class Refusal:
    """One thing in a compose file that the task may not have unasked.

    Attributes:
        where: The service, volume or network the key belongs to.
        what: The key and value, as the file wrote them.
        grant: The grant that allows it, or ``None`` when nothing does.
    """

    where: str
    what: str
    grant: str | None


@dataclass(frozen=True)
class _TaskPaths:
    """Where a task's relative paths are read from, and what counts as inside.

    Attributes:
        base: The environment directory as the converter anchors paths to it.
        root: The same directory with its own symlinks followed.
    """

    base: Path
    root: Path

    def clean(self, path: str, base: Path | None = None) -> Path:
        """A path made absolute and cleaned of ``..`` as text, as it is handed on."""
        return Path(os.path.normpath((base or self.base) / path))

    def resolve(self, path: str, base: Path | None = None) -> Path | None:
        """The file a cleaned path names once its symlinks are followed.

        ``None`` when it cannot be followed here (no permission, or not a
        path the system accepts).
        """
        try:
            return Path(os.path.realpath(self.clean(path, base)))
        except (OSError, ValueError):
            return None

    def inside(self, path: str, base: Path | None = None) -> bool:
        """Whether a path resolves under the task.

        A path that still holds a ``$``, starts with ``~`` or cannot be
        followed is not known here and does not count as inside.
        """
        if "$" in path or path.startswith("~"):
            return False
        resolved = self.resolve(path, base)
        return resolved is not None and resolved.is_relative_to(self.root)


def parse_compose_allow(value: object) -> frozenset[str]:
    """Read the ``compose_allow`` task parameter.

    Args:
        value: Grant names as a list, or as one comma-separated string (the
            form ``-T compose_allow=a,b`` gives).

    Returns:
        The set of grants.

    Raises:
        ValueError: A name is not a grant, or the value is not names at all
            (``-T compose_allow=on`` arrives as a boolean).
    """
    if value is None:
        return frozenset()
    if isinstance(value, str):
        names: list[Any] = value.split(",")
    elif isinstance(value, Sequence):
        names = list(value)
    else:
        names = [value]
    if not all(isinstance(name, str) for name in names):
        raise ValueError(
            "compose_allow takes grant names, as a comma-separated string or "
            f"a list; got {value!r}. The grants are: {', '.join(COMPOSE_GRANTS)}."
        )
    grants = frozenset(name.strip() for name in names if name.strip())
    unknown = sorted(grants - COMPOSE_GRANTS.keys())
    if unknown:
        raise ValueError(
            f"compose_allow: unknown grant(s) {', '.join(unknown)}. "
            f"The grants are: {', '.join(COMPOSE_GRANTS)}."
        )
    return grants


def compose_refusals(
    compose: Mapping[str, Any],
    environment_dir: Path,
    own_volumes: Iterable[str] = (),
    written: Mapping[str, Any] | None = None,
    no_network: bool = False,
) -> list[Refusal]:
    """List what a compose mapping asks for beyond the task's own containers.

    Args:
        compose: The compose file as a mapping, after variable substitution
            and before it becomes a ``ComposeConfig``.
        environment_dir: The task's ``environment/`` directory. Relative paths
            are read against it, as the converter resolves them.
        own_volumes: Names of volumes the converter itself supplies. A mount
            source that is one of them, or a path under one, is not a host
            path.
        written: The same file before substitution, which refusals quote.
            Where it does not have the shape of ``compose``, a refusal names
            the key alone. Defaults to ``compose``.
        no_network: Whether the task runs with no network. The converter then
            replaces a ``network_mode`` that still holds a ``$`` with ``none``
            on a service without ``networks``, so that value is not handed on
            and is not judged.

    Returns:
        Every refusal found, in file order.
    """
    refusals: list[Refusal] = []
    paths = _TaskPaths(
        base=Path(environment_dir), root=Path(os.path.realpath(environment_dir))
    )
    own = frozenset(own_volumes)
    shown = compose if written is None else written

    if "x-inspect_docker_sandbox" in compose:
        refusals.append(
            Refusal(
                "top level",
                "`x-inspect_docker_sandbox` (settings of the Docker sandbox are "
                "the runner's to make, not the task's)",
                None,
            )
        )
    for key in _UNSUPPORTED_TOP_LEVEL:
        if key in compose:
            refusals.append(Refusal("top level", f"`{key}`", None))

    for kind, external_key in (
        ("volume", _external_volume_key),
        ("network", _external_network_key),
    ):
        shown_resources = _mapping(shown.get(f"{kind}s"))
        for name, resource in _mapping(compose.get(f"{kind}s")).items():
            key = external_key(resource)
            if key:
                what = _as_written(
                    key, _mapping(shown_resources.get(name)), resource[key]
                )
                refusals.append(Refusal(f"{kind} '{name}'", what, "external-resources"))

    services = _mapping(compose.get("services"))
    shown_services = _mapping(shown.get("services"))
    for name, service in services.items():
        if isinstance(service, Mapping):
            refusals.extend(
                _service_refusals(
                    str(name),
                    service,
                    _mapping(shown_services.get(name)),
                    services,
                    paths,
                    own,
                    no_network,
                )
            )
    return refusals


def image_tag_refusal(
    service_name: str, image: str, own_image: str, written: str | None = None
) -> Refusal | None:
    """Refuse a build stored under a name that is not the task's own.

    A service with a build and an ``image`` stores what it builds under that
    name on the machine, where it stays and where later tasks find it. The
    task's own names are ``${MAIN_IMAGE_NAME}`` and names that start with it.

    Args:
        service_name: The service that builds.
        image: The name its build would be stored under.
        own_image: What ``${MAIN_IMAGE_NAME}`` expands to for this task.
        written: The name as the file wrote it, which the refusal quotes.
            Defaults to ``image``.

    Returns:
        The refusal, or ``None`` when the name is the task's own.
    """
    if image.startswith(own_image):
        return None
    return Refusal(
        f"service '{service_name}'",
        f"builds an image and stores it as `{image if written is None else written}`",
        "image-tags",
    )


def enforce_compose_policy(
    task_name: str,
    refusals: Sequence[Refusal],
    allow: frozenset[str],
) -> None:
    """Stop a task whose compose file asks for more than was allowed.

    Args:
        task_name: The task, for the error.
        refusals: What ``compose_refusals`` and ``image_tag_refusal`` found.
        allow: The grants the person running the eval gave.

    Raises:
        ValueError: Something is refused and not granted. The message lists
            every such item and the ``compose_allow`` value that allows them.
    """
    open_items = [r for r in refusals if r.grant is None or r.grant not in allow]
    if not open_items:
        return
    lines = [
        f"{task_name!r}: its docker-compose.yaml asks for access beyond the "
        "task's own containers:"
    ]
    for item in open_items:
        note = f"grant: {item.grant}" if item.grant else "not supported, no grant"
        lines.append(f"  - {item.where}: {item.what} ({note})")
    needed = sorted({r.grant for r in refusals if r.grant} | allow)
    if all(item.grant for item in open_items):
        value = ",".join(needed)
        lines.append(
            "Read the file first. To run the task with this access, pass "
            f"compose_allow={value} (-T compose_allow={value})."
        )
    else:
        lines.append(
            "A key marked not supported cannot be allowed; the task does not "
            "run on inspect_harbor as written."
        )
    raise ValueError("\n".join(lines))


def _service_refusals(
    name: str,
    service: Mapping[str, Any],
    shown: Mapping[str, Any],
    services: Mapping[str, Any],
    paths: _TaskPaths,
    own_volumes: frozenset[str],
    no_network: bool,
) -> list[Refusal]:
    where = f"service '{name}'"
    found: list[Refusal] = []

    def refuse(key: str, grant: str | None) -> None:
        found.append(Refusal(where, _as_written(key, shown, service[key]), grant))

    for key in _UNSUPPORTED_SERVICE:
        if key in service:
            found.append(Refusal(where, f"`{key}`", None))

    if _is_true(service.get("privileged")):
        refuse("privileged", "privileged")
    if service.get("devices"):
        refuse("devices", "devices")
    if _reserves_other_devices(service.get("deploy")):
        refuse("deploy", "devices")
    if any(
        _capability(cap) not in _DEFAULT_CAPABILITIES
        for cap in _listed(service.get("cap_add"))
    ):
        refuse("cap_add", "capabilities")
    if not all(
        _keeps_confinement(str(opt)) for opt in _listed(service.get("security_opt"))
    ):
        refuse("security_opt", "security-opt")
    if service.get("runtime"):
        refuse("runtime", "runtime")

    network_mode = service.get("network_mode")
    replaced_with_none = (
        no_network
        and isinstance(network_mode, str)
        and "$" in network_mode
        and not service.get("networks")
    )
    if (
        network_mode is not None
        and not replaced_with_none
        and not _network_mode_stays_inside(str(network_mode), services)
    ):
        refuse("network_mode", "host-namespaces")
    if str(service.get("cgroup") or "private") != "private":
        refuse("cgroup", "host-namespaces")

    if service.get("ports"):
        refuse("ports", "external-resources")
    if service.get("env_file"):
        refuse("env_file", "host-binds")

    build = service.get("build")
    if build is not None:
        for key in _UNSUPPORTED_BUILD:
            if isinstance(build, Mapping) and key in build:
                found.append(Refusal(where, f"`build.{key}`", None))
        if _build_reads_outside_task(build, paths):
            refuse("build", "host-binds")

    mounts = _listed(service.get("volumes"))
    shown_mounts = _listed(shown.get("volumes"))
    for index, mount in enumerate(mounts):
        grants = _mount_grants(mount, paths, own_volumes)
        if len(shown_mounts) == len(mounts):
            what = f"mount `{_show(shown_mounts[index])}`"
            if shown_mounts[index] != mount:
                what += _FILLED_IN
        else:
            what = f"mount {index + 1} of `volumes`"
        found.extend(Refusal(where, what, grant) for grant in grants)
    return found


def _as_written(key: str, shown: Mapping[str, Any], resolved: Any) -> str:
    """``key: value`` as the file wrote it, or the key alone when that is not known."""
    if key not in shown:
        return f"`{key}`"
    text = f"`{key}: {_show(shown[key])}`"
    return text + _FILLED_IN if shown[key] != resolved else text


def _build_reads_outside_task(build: Any, paths: _TaskPaths) -> bool:
    """Whether a build's context or Dockerfile is a host path outside the task."""
    if isinstance(build, Mapping):
        context, dockerfile = build.get("context"), build.get("dockerfile")
    else:
        context, dockerfile = build, None
    context_text = str(context) if context else "."
    if _is_remote_context(context_text):
        return False
    if "://" in context_text or not paths.inside(context_text):
        # Any other scheme is left as written by the converter and is not
        # known to stay inside the task.
        return True
    context_dir = paths.clean(context_text)
    return bool(dockerfile) and not paths.inside(str(dockerfile), context_dir)


def _mount_grants(
    mount: Any, paths: _TaskPaths, own_volumes: frozenset[str]
) -> list[str]:
    """The grants one ``volumes`` entry needs, short or long form."""
    if isinstance(mount, Mapping):
        mount_type = str(mount.get("type", "volume"))
        source = mount.get("source")
        read_only = _is_true(mount.get("read_only"))
        bind = _mapping(mount.get("bind"))
        writable_submounts = (
            str(bind.get("propagation") or "rprivate") not in _PRIVATE_PROPAGATION
            or str(bind.get("recursive") or "") == "writable"
        )
        if mount_type in _SELF_CONTAINED_MOUNT_TYPES:
            return []
        if mount_type != "bind" or not isinstance(source, str):
            return ["host-binds"]
    elif isinstance(mount, str):
        fields = mount.split(":")
        if len(fields) < 2:
            return []  # a container path alone: an anonymous volume
        source = fields[0]
        options = fields[2].split(",") if len(fields) > 2 else []
        # Compose takes the last of ``ro`` and ``rw``.
        access = [option for option in options if option in ("ro", "rw")]
        read_only = access[-1:] == ["ro"]
        writable_submounts = bool(_SHORT_PROPAGATION.intersection(options))
        if not _is_short_form_path(source):
            return []  # a named volume
    else:
        return ["host-binds"]

    first = source.split("/", 1)[0]
    if source in own_volumes or first in own_volumes:
        return []
    own_file = paths.inside(source) and read_only and not writable_submounts
    if _is_docker_socket(source, paths):
        return ["docker-socket"]
    if _holds_docker_socket(source, paths):
        # The directory is a host path in its own right.
        return ["docker-socket", "host-binds"]
    return [] if own_file else ["host-binds"]


def _reserves_other_devices(deploy: Any) -> bool:
    """Whether ``deploy`` reserves a device that is not a plain GPU request."""
    resources = _mapping(_mapping(deploy).get("resources"))
    devices = _mapping(resources.get("reservations")).get("devices")
    for device in _listed(devices):
        if not isinstance(device, Mapping):
            return True
        capabilities = {str(c) for c in _listed(device.get("capabilities"))}
        if str(device.get("driver") or "nvidia") != "nvidia":
            return True
        if not capabilities or not capabilities <= _GPU_CAPABILITIES:
            return True
    return False


def _network_mode_stays_inside(mode: str, services: Mapping[str, Any]) -> bool:
    if mode.startswith("service:"):
        name = mode.removeprefix("service:")
        return name in services or name == _MAIN_SERVICE
    return mode in _INSIDE_NETWORK_MODES


def _external_volume_key(volume: Any) -> str | None:
    """The key that makes a volume more than one the project creates."""
    if not isinstance(volume, Mapping):
        return None
    if volume.get("external"):
        return "external"
    if str(volume.get("driver") or "local") != "local":
        return "driver"
    if volume.get("driver_opts"):
        return "driver_opts"
    if volume.get("name"):
        return "name"
    return None


def _external_network_key(network: Any) -> str | None:
    """The key that makes a network more than one the project creates."""
    if not isinstance(network, Mapping):
        return None
    if network.get("external"):
        return "external"
    if str(network.get("driver") or "bridge") != "bridge":
        return "driver"
    return None


def _is_short_form_path(source: str) -> bool:
    """Whether a short-form mount source is a path and not a volume name."""
    return source.startswith((".", "/", "~")) or "$" in source


def _is_remote_context(context: str) -> bool:
    return context.startswith(_REMOTE_CONTEXT_PREFIXES)


def _is_docker_socket(source: str, paths: _TaskPaths) -> bool:
    if "$" in source or source.startswith("~"):
        return source.rstrip("/").endswith("docker.sock")
    return (paths.resolve(source) or paths.clean(source)).name == "docker.sock"


def _holds_docker_socket(source: str, paths: _TaskPaths) -> bool:
    """Whether a mount source is a directory the Docker socket is under.

    Both are compared as written and with symlinks followed, since ``/var``
    is itself a link on some systems.
    """
    if "$" in source or source.startswith("~"):
        return False
    cleaned = paths.clean(source)
    directories = {cleaned, paths.resolve(source) or cleaned}
    sockets = {Path(s) for s in _DOCKER_SOCKETS} | {
        Path(os.path.realpath(s)) for s in _DOCKER_SOCKETS
    }
    return any(
        socket.is_relative_to(directory)
        for socket in sockets
        for directory in directories
    )


def _keeps_confinement(option: str) -> bool:
    return option.replace("=", ":").strip() in (
        "no-new-privileges",
        "no-new-privileges:true",
    )


def _capability(value: Any) -> str:
    return str(value).upper().removeprefix("CAP_")


def _is_true(value: Any) -> bool:
    """Whether Inspect's compose model reads a value as true (``1``, ``"yes"``, ``"on"``)."""
    try:
        return _BOOL.validate_python(value)
    except ValidationError:
        return False


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _listed(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, Mapping):
        return list(value.items())
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _show(value: Any) -> str:
    """A value as YAML would write it on one line, cut to a readable length."""
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, default=str)
        except TypeError:  # a mapping key JSON cannot write, such as a date
            text = str(value)
    return text if len(text) <= 120 else text[:117] + "..."

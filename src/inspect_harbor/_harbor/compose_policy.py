r"""What a task's compose file may ask of the machine it runs on.

A Harbor task ships its own ``environment/docker-compose.yaml``. Most of what
such a file says stays inside the task's own containers, and the converter
passes it on. Some keys reach further: they give a container the machine's
devices, its network, its Docker socket, or files outside the task. Those
stop the task at load unless the person running the eval allowed them with
the ``compose_allow`` task parameter, one named grant per kind of access.
``all`` gives every grant, and a task that uses one is then named in the log
with the grants it used. A task cannot grant itself anything.

Design notes:

- The check reads the mapping after the converter's variable substitution, so
  it judges what Docker would receive: ``network_mode: ${NETWORK_MODE:-bridge}``
  is ``bridge`` unless the variable is in ``host_env_allow`` and the host
  sets it. A value that still holds a ``$`` afterwards (a form only Compose
  expands) is not known here and never passes as the harmless one. A
  variable set in the host environment is not a grant. Such a value is
  judged as ``none`` where it is never handed on:
  in a task with ``network_mode = "no-network"`` the converter replaces a
  ``network_mode`` it could not resolve with ``none``, on a service without
  ``networks``. A reference that is still there for Compose to fill in from
  the host is to a variable in ``host_env_allow``: the converter stops a
  task that leaves one to any other variable.
- A mount is inside the task when its resolved source is under the task's
  ``environment/`` directory. Read-only mounts of the task's own files need
  no grant; writable ones do, and so does anything outside the task. A
  source the check does not find there is not counted as one of the task's
  files, and its refusal says that it was not found.
- A short-form mount is split the way Compose splits it, which keeps a
  single letter and the ``:`` after it together as a Windows drive. Compose
  reads such a source, or one that starts with two backslashes, as a path. On
  a Windows host a source that names a drive and a path from its root
  (``C:\data``, ``C:/data``) is judged like any other path. Every other such
  source, and all of them on another host, is not one the check can follow,
  so it needs ``docker-socket`` and ``host-binds`` both.
- Which characters outside ASCII are letters depends on the Unicode version,
  and Compose's need not be this interpreter's. Where one of them stands alone
  before a ``:`` in a short-form mount, the split is not taken as known, so
  the mount needs both grants.
- Compose ends a field of a short-form mount at a NUL as well as at a ``:``,
  so a mount with a NUL in it needs both grants.
- On a Windows host Compose hands a mount source that starts with ``/`` to
  Docker as written, so it names no file the check can look at. It is judged
  by its text: the Docker socket and the directories above it as on any
  host, anything else as a path outside the task. A build context that
  starts with ``/`` is different: Compose reads it there as a path under
  its project directory, so it is judged under the task's ``environment/``.
- A mount source that still holds a ``$`` may turn out to be any path, the
  Docker socket included, so it needs ``docker-socket`` and ``host-binds``
  both, and its refusal says that the source is not known. So does a
  one-field mount with a ``$``, and a long-form mount whose ``type`` holds
  one. A source that is ``~`` or starts with ``~/`` is judged as Compose
  reads it, the home directory followed by the rest. A ``~`` followed by a
  name has been read in more than one way by Compose, as that name in the
  home directory or as a path of its own, so it needs both grants too. No
  source that starts with ``~`` is one of the task's files.
- ``network_mode`` may be ``bridge``, ``none``, ``default`` or
  ``service:<name>`` for a service the file declares or for ``main``, which
  the converter adds to a file without one. Any other value names the
  machine's own network, a container or a network of another project.
- A path is judged as the converter hands it on: made absolute against the
  environment directory, cleaned of ``..`` without looking at the disk, then
  followed through symlinks. The converter emits that same cleaned string
  for relative and absolute paths alike, so what is judged is what Docker
  opens. Following symlinks first would call ``./link/../..`` inside the
  task.
- A build context written as a URL or a ``git@`` remote is handed on as
  written. It is not a path the check can follow, so it is not known to stay
  inside the task and needs ``host-binds``.
- Docker's build may read a build path as another one, so a path in the task
  of a form it may rewrite (see ``build_keeps_name``) is not known to
  stay inside it and needs ``host-binds`` too.
- Booleans are read as Inspect's compose model reads them, so ``privileged:
  "yes"`` is privileged.
- The rules read mappings, lists, text, numbers, booleans, nulls and dates.
  YAML can also write binary data (``!!binary``), a set or a list of pairs.
  Compose reads binary data as the text it encodes, and Inspect's compose
  model turns all three into text and lists on the way to the sandbox, so
  they would be handed on as something the rules had not read. A file that
  holds one, as a key or as a value, does not load, and no grant changes
  that.
- A GPU request under ``deploy`` (``driver: nvidia`` or none, capabilities of
  a GPU) needs no grant, like ``gpus`` in ``task.toml``. Any other device
  reservation is a device.
- The keys in the ``_UNSUPPORTED_*`` lists below are ones Inspect's compose
  model does not accept. They cannot be granted: the task would stop at the
  model anyway. They are reported here with the check's own error.
- A top-level key that starts with ``x-inspect_`` holds settings of an Inspect
  sandbox provider. Those are the runner's to make, so a task that sets one
  does not load, and no grant changes that.
- A refusal quotes the file as it was written, before substitution. Only
  values are substituted, so a service, volume or network is called by the
  name the file gives it.
- A short-form mount with a ``$`` left in its target or its options (Compose
  fills it in before it splits the mount, so either may change), a
  ``bind.recursive`` other than ``enabled``, ``disabled`` or ``readonly``,
  and an ``external`` that is not a boolean are not taken as the harmless
  one.
- Text a refusal quotes from the file is put on one line: a character that
  does not print, a line break included, is written as its escape.
- A ``deploy`` or a mount that the converter replaces is not handed on, and
  needs no grant.
- ``sysctls`` and ``extra_hosts`` are not checked. Docker only applies
  sysctls scoped to the container, and ``host-gateway`` names an address the
  container can already reach.
- The check is the same for every task source and sandbox provider.
"""

import itertools
import json
import logging
import os
import posixpath
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import TypeAdapter, ValidationError

logger = logging.getLogger(__name__)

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
        "files, `env_file`, and build inputs outside the task or with a path "
        "that Docker's build could read as another one"
    ),
    "external-resources": (
        "external networks and volumes, ones with a fixed `name` or "
        "`driver_opts`, a network with `ipam`, and published `ports`"
    ),
    "image-tags": "a built image stored under a name that is not the task's own",
}
# ``compose_allow`` takes this in place of the names, for every grant.
ALL_GRANTS = "all"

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
# ``bind.recursive`` values that leave submounts read-only or out.
_READ_ONLY_RECURSIVE = frozenset({"enabled", "disabled", "readonly"})
_SHORT_PROPAGATION = frozenset(
    {"shared", "slave", "rshared", "rslave"}
)  # short-form options other than the private modes
# One character outside ASCII alone before a ``:`` in a short-form mount, which
# Compose may read as a drive letter.
_MAY_BE_DRIVE = re.compile(r"(?:^|:)[^\x00-\x7f]:")
_INSIDE_NETWORK_MODES = frozenset({"", "bridge", "none", "default"})
# What a GPU request may say (the NVIDIA runtime's capability names).
_GPU_CAPABILITIES = frozenset({"gpu", "nvidia", "compute", "utility"})
_BOOL = TypeAdapter(bool)
# What a YAML scalar may be for the rules to read it. A date is here because
# it can only become the text of a date.
_PLAIN_SCALARS = (str, int, float, bool, type(None), date)
# Added to a quoted value that substitution changed.
_FILLED_IN = ", as the environment fills it in"
# Added to a mount whose source is a path in the task that is not there.
_NOT_FOUND = ", source not found in the task"
# Added to a mount whose source Compose has yet to fill in.
_NOT_KNOWN = ", source not known while a `$` is left in it"
# Added to a build with a path that Docker's build may read as another one.
_MAY_CHANGE = (
    ", a path in it holds `%{`, `${` or a character that Docker's build may "
    "rewrite, so it could read it as another path"
)
# Unicode categories Docker's build is not known to keep: control characters,
# unassigned ones, private use, and bytes that are not UTF-8.
_NOT_KEPT = frozenset({"Cc", "Cn", "Co", "Cs"})
# It inserts a character into a run of combining marks after this many.
_MAX_COMBINING_MARKS = 30
_DOCKER_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
# How much of a value a refusal quotes.
_SHOWN_LENGTH = 120
# Top-level keys that hold settings of an Inspect sandbox provider.
_SANDBOX_SETTINGS_PREFIX = "x-inspect_"
# Harbor's agent service, which the converter adds to a file without one.
_MAIN_SERVICE = "main"
# What an error about the ``compose_allow`` value itself ends with.
_GRANT_NAMES = (
    f"The grants are: {', '.join(COMPOSE_GRANTS)}. `{ALL_GRANTS}` gives every one."
)


@dataclass(frozen=True)
class Refusal:
    """One thing in a compose file that the task may not have unasked.

    Attributes:
        where: The service, volume or network the key belongs to.
        what: The key and value, as the file wrote them.
        grant: The grant that allows it, or ``None`` when nothing does.
        service: The service's name after substitution, for a service key.
            It finds the service in the converted config and is never shown.
        key: The service key that was judged.
        index: For ``volumes``, which mount of the list.
    """

    where: str
    what: str
    grant: str | None
    service: str | None = field(default=None, repr=False, compare=False)
    key: str | None = field(default=None, repr=False, compare=False)
    index: int | None = field(default=None, repr=False, compare=False)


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
        if "\0" in path:
            return None  # only some hosts raise for it below
        try:
            return Path(os.path.realpath(self.clean(path, base)))
        except (OSError, ValueError):
            return None

    def exists(self, path: str) -> bool:
        """Whether a path names something that is there now."""
        resolved = self.resolve(path)
        return resolved is not None and os.path.exists(resolved)

    def inside(self, path: str, base: Path | None = None) -> bool:
        """Whether a path resolves under the task.

        A path that still holds a ``$``, starts with ``~`` or cannot be
        followed is not known here and does not count as inside. The ``$``
        may also come from the directory the path is read against.
        """
        if "$" in path or path.startswith("~"):
            return False
        if "$" in str(self.clean(path, base)):
            return False
        resolved = self.resolve(path, base)
        return resolved is not None and resolved.is_relative_to(self.root)


def build_keeps_name(path: Path | str) -> bool:
    """Whether a path is of a form that Docker's build does not read as another.

    Compose builds through Buildx Bake, which reads ``%{`` and ``${`` as
    templates and puts text in Unicode's composed form (NFC). It inserts a
    character into a long run of combining marks, and it can take a character
    above U+FFFF for another one. So the path has to be composed already, hold
    no such run, and hold only characters up to U+FFFF that are assigned and
    are not control characters.
    """
    text = str(path)
    if "%{" in text or "${" in text or not unicodedata.is_normalized("NFC", text):
        return False
    if any(c > "\uffff" or unicodedata.category(c) in _NOT_KEPT for c in text):
        return False
    decomposed = unicodedata.normalize("NFKD", text)
    runs = itertools.groupby(decomposed, _combines)
    return all(len(list(run)) <= _MAX_COMBINING_MARKS for marks, run in runs if marks)


def build_keeps_directory(directory: Path) -> bool:
    """Whether Docker's build does not read a directory as another one.

    Compose hands the build a context as it is given, and a Dockerfile by the
    real path of its directory.
    """
    return build_keeps_name(directory) and build_keeps_name(os.path.realpath(directory))


def parse_compose_allow(value: object) -> frozenset[str]:
    """Read the ``compose_allow`` task parameter.

    Args:
        value: Grant names as a list, or as one comma-separated string (the
            form ``-T compose_allow=a,b`` gives). ``all`` stands for every
            grant.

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
            f"a list; got {value!r}. {_GRANT_NAMES}"
        )
    grants = frozenset(name.strip() for name in names if name.strip())
    unknown = sorted(grants - COMPOSE_GRANTS.keys() - {ALL_GRANTS})
    if unknown:
        raise ValueError(
            f"compose_allow: unknown grant(s) {', '.join(unknown)}. {_GRANT_NAMES}"
        )
    if ALL_GRANTS in grants:
        return frozenset(COMPOSE_GRANTS)
    return grants


def allows_everything(allow: frozenset[str]) -> bool:
    """Whether every grant was given, by ``all`` or by naming each one."""
    return allow >= COMPOSE_GRANTS.keys()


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
            Substitution changes values only, so it has the names that
            ``compose`` has. Defaults to ``compose``.
        no_network: Whether the task runs with no network. The converter then
            replaces a ``network_mode`` that still holds a ``$`` with ``none``
            on a service without ``networks``, so that value is not handed on
            and is not judged.

    Returns:
        Every refusal found, in file order. For a mapping with a key or value
        the rules cannot read (see ``_unreadable_refusals``), only those.
    """
    refusals = _unreadable_refusals(compose)
    if refusals:
        return refusals
    paths = _TaskPaths(
        base=Path(environment_dir), root=Path(os.path.realpath(environment_dir))
    )
    own = frozenset(own_volumes)
    shown = compose if written is None else written

    for key in compose:
        if str(key).startswith(_SANDBOX_SETTINGS_PREFIX):
            refusals.append(
                Refusal(
                    "top level",
                    f"`{_show(str(key))}` (settings of an Inspect sandbox are "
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
        resources = _mapping(compose.get(f"{kind}s"))
        shown_resources = _mapping(shown.get(f"{kind}s"))
        for name, resource in resources.items():
            key = external_key(resource)
            if key:
                where, shown_resource = _entry_as_written(kind, name, shown_resources)
                what = _as_written(key, shown_resource, resource[key])
                refusals.append(Refusal(where, what, "external-resources"))

    services = _mapping(compose.get("services"))
    shown_services = _mapping(shown.get("services"))
    for name, service in services.items():
        if isinstance(service, Mapping):
            where, shown_service = _entry_as_written("service", name, shown_services)
            refusals.extend(
                _service_refusals(
                    str(name),
                    where,
                    service,
                    shown_service,
                    services,
                    paths,
                    own,
                    no_network,
                )
            )
    return refusals


def image_tag_refusal(
    service_name: str,
    image: str,
    own_image: str | None,
    compose: Mapping[str, Any],
    written: Mapping[str, Any] | None = None,
) -> Refusal | None:
    """Refuse a build stored under a name that is not the task's own.

    A service with a build and an ``image`` stores what it builds under that
    name on the machine, where it stays and where later tasks find it. The
    task's own names are ``${MAIN_IMAGE_NAME}`` and names that start with it.
    A name that still holds a ``$`` is not known to be one of them.

    Args:
        service_name: The service that builds, as ``compose`` names it.
        image: The name its build would be stored under.
        own_image: What ``${MAIN_IMAGE_NAME}`` expands to for this task, or
            ``None`` when that could not be worked out. No name is then
            known to be the task's own.
        compose: The compose file as a mapping, after variable substitution.
        written: The same file before substitution, which the refusal
            quotes. Defaults to ``compose``.

    Returns:
        The refusal, or ``None`` when the name is the task's own.
    """
    if own_image is not None and image.startswith(own_image) and "$" not in image:
        return None
    shown = compose if written is None else written
    where, shown_service = _entry_as_written(
        "service", service_name, _mapping(shown.get("services"))
    )
    written_image = shown_service.get("image", image)
    stored = f"stores it as `{_show(written_image)}`"
    if written_image != image:
        stored += _FILLED_IN
    return Refusal(
        where, f"builds an image and {stored}", "image-tags", service_name, "image"
    )


def enforce_compose_policy(
    task_name: str,
    refusals: Sequence[Refusal],
    allow: frozenset[str],
) -> None:
    """Stop a task whose compose file asks for more than was allowed.

    When every grant was given, a task that loads is named in a warning with
    the grants it used, since the person running the eval did not name them.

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
        used = sorted({r.grant for r in refusals if r.grant})
        if used and allows_everything(allow):
            logger.warning(
                "%r: compose_allow allows everything, and its "
                "docker-compose.yaml uses: %s.",
                task_name,
                ", ".join(used),
            )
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


def short_form_fields(mount: str) -> list[str]:
    """A short-form mount split at ``:`` the way Compose splits it.

    Compose keeps a single letter and the ``:`` after it together, as the
    start of a Windows drive path.
    """
    fields: list[str] = []
    current = ""
    for char in mount:
        if char == ":" and not (len(current) == 1 and current.isalpha()):
            fields.append(current)
            current = ""
        else:
            current += char
    return [*fields, current]


def is_drive_path(source: str) -> bool:
    r"""Whether a mount source is a drive path this host can follow.

    True on a Windows host for a drive letter, ``:`` and a path from the
    drive's root (``C:\data``, ``C:/data``). On any other host such a source
    names nothing that can be looked at, and neither does ``C:data`` anywhere:
    Compose joins it to its own project directory.
    """
    return (
        os.name == "nt"
        and source[:1].isascii()
        and source[:1].isalpha()
        and source[1:2] == ":"
        and source[2:3] in ("\\", "/")
    )


def is_docker_host_path(source: str) -> bool:
    """Whether a mount source is one this host hands to Docker as written.

    Compose leaves a source that starts with ``/`` as it is on every host. On
    a Windows host that is no path of the host's own: Docker reads it where
    its containers run.
    """
    return os.name == "nt" and source.startswith("/")


def clean_docker_host_path(source: str) -> str:
    """A source that starts with ``/``, cleaned of ``..`` and doubled slashes as text."""
    return posixpath.normpath("/" + source.lstrip("/"))


def build_path_on_this_host(path: str) -> str:
    r"""A build context as Compose reads it on this host.

    On a Windows host a path with a root and no drive (``/srv/db``,
    ``\srv\db``) is not absolute to Compose, which joins it to its project
    directory. The root is dropped here so that joining it to the task's
    environment directory gives the same place.
    """
    if os.name == "nt":
        drive, rest = os.path.splitdrive(path)
        if not drive and rest[:1] in ("/", "\\"):
            return rest.lstrip("/\\")
    return path


def _unreadable_refusals(compose: Any) -> list[Refusal]:
    """Refusals for each key or value that is not plain YAML.

    Plain is a mapping, a list, text, a number, a boolean, a null or a date.
    Anything else (``!!binary``, ``!!set``, ``!!pairs``, ``!!omap``) reaches
    the sandbox as text or a list that no rule read, so nothing grants it.

    A mapping or list the file reuses through a YAML alias is one object
    here. It is walked once, at the first place that refers to it, so the
    walk is as long as the file and ends when a node refers to itself.
    """
    refusals: list[Refusal] = []
    walked: set[int] = set()

    def walk(node: Any, where: str) -> None:
        if isinstance(node, Mapping | list):
            if id(node) in walked:
                return
            walked.add(id(node))
        if isinstance(node, Mapping):
            for key, value in node.items():
                if isinstance(key, _PLAIN_SCALARS):
                    shown = _show(str(key))
                    walk(value, f"{where}.{shown}" if where else shown)
                else:
                    what = f"a key written as {_yaml_tag(key)}"
                    refusals.append(Refusal(_place(where), what, None))
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{where}[{index}]")
        elif not isinstance(node, _PLAIN_SCALARS):
            what = f"a value written as {_yaml_tag(node)}"
            refusals.append(Refusal(_place(where), what, None))

    walk(compose, "")
    return refusals


def _place(where: str) -> str:
    return f"`{where}`" if where else "top level"


def _yaml_tag(node: Any) -> str:
    if isinstance(node, bytes):
        return "`!!binary` (write it as plain text)"
    if isinstance(node, (set, frozenset)):
        return "`!!set` (write it as a list)"
    if isinstance(node, tuple):
        return "`!!pairs` or `!!omap` (write it as a list or a mapping)"
    return f"`{type(node).__name__}`"


def _service_refusals(
    name: str,
    where: str,
    service: Mapping[str, Any],
    shown: Mapping[str, Any],
    services: Mapping[str, Any],
    paths: _TaskPaths,
    own_volumes: frozenset[str],
    no_network: bool,
) -> list[Refusal]:
    found: list[Refusal] = []

    def refuse(key: str, grant: str | None, note: str = "") -> None:
        what = _as_written(key, shown, service[key]) + note
        found.append(Refusal(where, what, grant, name, key))

    for key in _UNSUPPORTED_SERVICE:
        if key in service:
            found.append(Refusal(where, f"`{key}`", None, name, key))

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
        _keeps_confinement(_text(opt)) for opt in _listed(service.get("security_opt"))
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
        and not _network_mode_stays_inside(_text(network_mode), services)
    ):
        refuse("network_mode", "host-namespaces")
    if _text(service.get("cgroup") or "private") != "private":
        refuse("cgroup", "host-namespaces")

    if service.get("ports"):
        refuse("ports", "external-resources")
    if service.get("env_file"):
        refuse("env_file", "host-binds")

    build = service.get("build")
    if build is not None:
        for key in _UNSUPPORTED_BUILD:
            if isinstance(build, Mapping) and key in build:
                found.append(Refusal(where, f"`build.{key}`", None, name, "build"))
        note = _build_grant_note(build, paths)
        if note is not None:
            refuse("build", "host-binds", note)

    mounts = _listed(service.get("volumes"))
    shown_mounts = _listed(shown.get("volumes"))
    for index, mount in enumerate(mounts):
        grants, note = _mount_grants(mount, paths, own_volumes)
        if len(shown_mounts) == len(mounts):
            what = f"mount `{_show(shown_mounts[index])}`"
            if _differs(shown_mounts[index], mount):
                what += _FILLED_IN
        else:
            what = f"mount {index + 1} of `volumes`"
        what += note
        found.extend(
            Refusal(where, what, grant, name, "volumes", index) for grant in grants
        )
    return found


def _entry_as_written(
    kind: str, name: Any, shown: Mapping[str, Any]
) -> tuple[str, Mapping[str, Any]]:
    """How a refusal calls a service, volume or network, and the entry as written.

    Args:
        kind: ``service``, ``volume`` or ``network``.
        name: The entry's name.
        shown: The block as the file wrote it.

    Returns:
        What to call the entry, and the entry as written (empty for a
        service the converter added, which the file does not have).
    """
    if name not in shown:
        return f"{kind} '{name}'", {}
    return f"{kind} '{_show(str(name))}'", _mapping(shown[name])


def _as_written(key: str, shown: Mapping[str, Any], resolved: Any) -> str:
    """``key: value`` as the file wrote it, or the key alone when that is not known."""
    if key not in shown:
        return f"`{key}`"
    text = f"`{key}: {_show(shown[key])}`"
    return text + _FILLED_IN if _differs(shown[key], resolved) else text


def _build_grant_note(build: Any, paths: _TaskPaths) -> str | None:
    """Whether a build may read a path outside the task.

    Compose hands the build the context as written, and the Dockerfile as the
    real path of its directory with the file's name as written.

    Returns:
        ``None`` when the build reads the task's own files. Otherwise what
        the refusal adds: nothing for a path outside the task, or that
        Docker's build could read a path in the task as another one.
    """
    if isinstance(build, Mapping):
        context, dockerfile = build.get("context"), build.get("dockerfile")
    else:
        context, dockerfile = build, None
    context_text = _text(context) if context else "."
    if _is_url_context(context_text):
        return ""
    context_text = build_path_on_this_host(context_text)
    if not paths.inside(context_text):
        return ""
    context_dir = paths.clean(context_text)
    if dockerfile and not paths.inside(_text(dockerfile), context_dir):
        return ""
    given = paths.clean(_text(dockerfile or "Dockerfile"), context_dir)
    followed = Path(os.path.realpath(given.parent)) / given.name
    if all(build_keeps_name(path) for path in (context_dir, given, followed)):
        return None
    return _MAY_CHANGE


def _mount_grants(
    mount: Any, paths: _TaskPaths, own_volumes: frozenset[str]
) -> tuple[list[str], str]:
    """The grants one ``volumes`` entry needs, short or long form.

    Returns:
        The grants, and what the refusal adds about the source: nothing,
        that it is a path inside the task that was not found there, or that
        it is not known until Compose fills it in.
    """
    unknown = ["docker-socket", "host-binds"]
    if isinstance(mount, Mapping):
        mount_type = _text(mount.get("type", "volume"))
        source = mount.get("source")
        read_only = _is_true(mount.get("read_only"))
        bind = _mapping(mount.get("bind"))
        writable_submounts = (
            _text(bind.get("propagation") or "rprivate") not in _PRIVATE_PROPAGATION
            or _text(bind.get("recursive") or "enabled") not in _READ_ONLY_RECURSIVE
        )
        if "$" in mount_type:
            return unknown, ""  # Compose may make a bind of it
        if mount_type in _SELF_CONTAINED_MOUNT_TYPES:
            return [], ""
        if mount_type != "bind" or not isinstance(source, str):
            return ["host-binds"], ""
    elif isinstance(mount, str):
        if "\0" in mount or _MAY_BE_DRIVE.search(mount):
            return unknown, ""  # Compose may split it elsewhere
        fields = short_form_fields(mount)
        if len(fields) < 2:
            # A container path alone is an anonymous volume. With a ``$``
            # left in it, Compose may make any mount of it.
            return (unknown, _NOT_KNOWN) if "$" in mount else ([], "")
        source = fields[0]
        options = fields[2].split(",") if len(fields) > 2 else []
        # Compose takes the last of ``ro`` and ``rw``. It fills in a ``$``
        # before it splits the mount, so one left in the target or the
        # options may change either.
        access = [option for option in options if option in ("ro", "rw")]
        known = not any("$" in field for field in fields[1:])
        read_only = known and access[-1:] == ["ro"]
        writable_submounts = bool(_SHORT_PROPAGATION.intersection(options))
        if not _is_short_form_path(source):
            return [], ""  # a named volume
        if _is_windows_path(source) and not is_drive_path(source):
            # Not a path this host can follow. Compose joins a drive path
            # without a slash to its project directory, which is not the
            # task's.
            return unknown, ""
    else:
        return ["host-binds"], ""

    first = source.split("/", 1)[0]
    if source in own_volumes or first in own_volumes:
        return [], ""
    if "$" in source:
        return unknown, _NOT_KNOWN
    if is_docker_host_path(source):
        return _docker_host_path_grants(source), ""
    judged = _home_path(source) if source.startswith("~") else source
    if judged is None:
        return unknown, ""  # see ``_home_path``
    if _is_docker_socket(judged, paths):
        return ["docker-socket"], ""
    if _holds_docker_socket(judged, paths):
        # The directory is a host path in its own right.
        return ["docker-socket", "host-binds"], ""
    if not paths.inside(source):
        return ["host-binds"], ""
    if not paths.exists(source):
        return ["host-binds"], _NOT_FOUND
    own_file = read_only and not writable_submounts
    return ([] if own_file else ["host-binds"]), ""


def _reserves_other_devices(deploy: Any) -> bool:
    """Whether ``deploy`` reserves a device that is not a plain GPU request."""
    resources = _mapping(_mapping(deploy).get("resources"))
    devices = _mapping(resources.get("reservations")).get("devices")
    for device in _listed(devices):
        if not isinstance(device, Mapping):
            return True
        capabilities = {_text(c) for c in _listed(device.get("capabilities"))}
        if _text(device.get("driver") or "nvidia") != "nvidia":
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
    if "external" in volume and _is_external(volume["external"]):
        return "external"
    if _text(volume.get("driver") or "local") != "local":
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
    if "external" in network and _is_external(network["external"]):
        return "external"
    if _text(network.get("driver") or "bridge") != "bridge":
        return "driver"
    if network.get("name"):
        # Compose joins a network of that name when another project made it.
        return "name"
    # These two set up the machine's side of the network: its interface
    # and the address range routed to it.
    if network.get("driver_opts"):
        return "driver_opts"
    if network.get("ipam"):
        return "ipam"
    return None


def _docker_host_path_grants(source: str) -> list[str]:
    """The grants for a source that is handed to Docker as written.

    Judged by its text alone. A backslash in it may be read as a separator or
    as part of a name, so such a source is not known.
    """
    if "\\" in source:
        return ["docker-socket", "host-binds"]
    cleaned = PurePosixPath(clean_docker_host_path(source))
    if cleaned.name == "docker.sock":
        return ["docker-socket"]
    if any(PurePosixPath(socket).is_relative_to(cleaned) for socket in _DOCKER_SOCKETS):
        return ["docker-socket", "host-binds"]
    return ["host-binds"]


def _is_short_form_path(source: str) -> bool:
    """Whether a short-form mount source is a path and not a volume name."""
    return (
        source.startswith((".", "/", "~")) or "$" in source or _is_windows_path(source)
    )


def _is_windows_path(source: str) -> bool:
    """Whether Compose reads a source as a Windows drive or network path."""
    return source.startswith(r"\\") or (source[:1].isalpha() and source[1:2] == ":")


def _combines(character: str) -> bool:
    """Whether a character may combine with the one before it.

    The vowels and final consonants of Hangul do so as marks do.
    """
    return (
        unicodedata.category(character).startswith("M")
        or "\u1160" <= character <= "\u11ff"
    )


def _is_url_context(context: str) -> bool:
    """Whether a build context is written as a URL or a ``git@`` remote."""
    return "://" in context or context.startswith("git@")


def _home_path(source: str) -> str | None:
    """A source that starts with ``~`` as Compose reads it.

    Compose puts the home directory in place of a ``~`` that stands alone or
    is followed by ``/``, and reads the rest as a path under it, so
    ``~/../../var/run`` is ``/var/run``. ``None`` when the path is not known
    here: ``HOME`` is not set, and Compose then leaves the ``~`` in place, or
    the ``~`` is followed by a name, which Compose has read both as that name
    in the home directory and as a path of its own.
    """
    home = os.environ.get("HOME")
    if not home or source[1:2] not in ("", "/"):
        return None
    return os.path.normpath(f"{home}/{source[1:]}")


def _is_docker_socket(source: str, paths: _TaskPaths) -> bool:
    return (paths.resolve(source) or paths.clean(source)).name == "docker.sock"


def _holds_docker_socket(source: str, paths: _TaskPaths) -> bool:
    """Whether a mount source is a directory the Docker socket is under.

    The source is compared as written and with symlinks followed. So is the
    socket, which has a third name where it is a symlink itself and a
    directory above it is one too (``/var`` on some systems): its own name
    under its directory with that directory's symlinks followed.
    """
    cleaned = paths.clean(source)
    directories = {cleaned, paths.resolve(source) or cleaned}
    sockets: set[Path] = set()
    for socket in map(Path, _DOCKER_SOCKETS):
        directory = paths.resolve(str(socket.parent)) or socket.parent
        sockets |= {
            socket,
            paths.resolve(str(socket)) or socket,
            directory / socket.name,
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
    return _text(value).upper().removeprefix("CAP_")


def _is_true(value: Any) -> bool:
    """Whether Inspect's compose model reads a value as true (``1``, ``"yes"``, ``"on"``)."""
    try:
        return _BOOL.validate_python(value)
    except ValidationError:
        return False


def _is_external(value: Any) -> bool:
    """Whether an ``external`` value takes the resource from outside the project.

    Compose reads the key as a boolean, so ``"false"`` and ``"no"`` are not
    external. Anything that is not a boolean is taken as external: the older
    mapping form (``external: {name: ...}``) is, and so may be a value that
    still holds a ``$``.
    """
    try:
        return _BOOL.validate_python(value)
    except ValidationError:
        return True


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


def _text(value: Any) -> str:
    """A value as the text a rule compares.

    A mapping or a list is written only as far as ``_show`` goes. No rule
    accepts one, and a YAML alias can make one too large to write out.
    """
    return str(value) if isinstance(value, _PLAIN_SCALARS) else _show(value)


def _differs(written: Any, resolved: Any) -> bool:
    """Whether substitution changed a value.

    Substitution keeps the shape of the file, so the two are read together,
    part by part. A pair of nodes met again through a YAML alias is not
    compared again, and the parts still to compare wait in a list, so
    neither the size nor the depth that aliases give a value is a limit.
    """
    sequence = list | tuple  # ``_listed`` makes pairs of a mapping
    compared: set[tuple[int, int]] = set()
    waiting = [(written, resolved)]
    while waiting:
        before, after = waiting.pop()
        if before is after:
            continue  # substitution hands back what it did not change
        both_mappings = isinstance(before, Mapping) and isinstance(after, Mapping)
        both_lists = isinstance(before, sequence) and isinstance(after, sequence)
        if not both_mappings and not both_lists:
            if before != after:
                return True
        elif (id(before), id(after)) not in compared:
            compared.add((id(before), id(after)))
            if len(before) != len(after):
                return True
            if both_lists:
                waiting.extend(zip(before, after, strict=True))
            elif before.keys() != after.keys():
                return True
            else:
                waiting.extend((item, after[key]) for key, item in before.items())
    return False


def _show(value: Any) -> str:
    """A value as YAML would write it on one line, cut to a readable length.

    A character that does not print (a line break, a control or formatting
    character) is written as its escape, so text from a task's file stays
    inside the line that quotes it.
    """
    text = value if isinstance(value, str) else _json_start(value, _SHOWN_LENGTH + 1)
    text = "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode()
        for char in text
    )
    return text if len(text) <= _SHOWN_LENGTH else text[: _SHOWN_LENGTH - 3] + "..."


def _json_start(value: Any, length: int) -> str:
    """A value as JSON on one line, written until it is ``length`` long.

    Stopping there keeps the work small for a value that YAML aliases make
    large, and ends it for one that holds itself.
    """
    parts: list[str] = []
    room = length

    def write(text: str) -> bool:
        nonlocal room
        parts.append(text)
        room -= len(text)
        return room > 0

    def walk(node: Any) -> bool:
        if isinstance(node, Mapping):
            if not write("{"):
                return False
            for count, (key, item) in enumerate(node.items()):
                comma = ", " if count else ""
                if not (write(f"{comma}{_json_key(key)}: ") and walk(item)):
                    return False
            return write("}")
        if isinstance(node, list | tuple):
            if not write("["):
                return False
            for count, item in enumerate(node):
                if not (write(", " if count else "") and walk(item)):
                    return False
            return write("]")
        return write(json.dumps(node, default=str))

    walk(value)
    return "".join(parts)


def _json_key(key: Any) -> str:
    """A mapping key as JSON writes it: text as it is, anything else quoted."""
    if isinstance(key, str):
        return json.dumps(key)
    if key is None or isinstance(key, bool | int | float):
        return f'"{json.dumps(key)}"'
    return json.dumps(str(key))

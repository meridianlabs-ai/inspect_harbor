"""Move a task's artifacts from the agent's sandbox to a separate verifier.

A separate-mode verifier starts from its own image, so the files it grades
have to be carried over: ``/logs/artifacts`` plus the task's ``artifacts``
entries, each restored at its source path. ``transfer_artifacts`` moves one
entry at a time: ``tar`` packs it in the agent's sandbox, the archive is read
into host memory, ``rebuild_archive`` turns it into an archive inspect_harbor
wrote itself, and that is uploaded and extracted in the verifier.

We follow Harbor's rules for what is transferred: the entry list and its
order, ``exclude`` patterns for directories, a missing source being skipped,
directory targets emptied before they are filled, and collection being
best-effort.

Design notes, where inspect_harbor decides for itself:

* **The verifier is running before anything is read.** Artifacts are moved
  one at a time, each under one of ``MAX_CONCURRENT_TRANSFERS`` slots shared
  by the whole eval, and an artifact's bytes are released before the next is
  read. Host memory for archives therefore grows with the slots and the
  size of one artifact, not with how many samples are being scored.
  That holds where the provider refuses a file over the limit as it reads
  it; one that checks the size first reads whole a file that grew since.
  The names of the members a scoring call moved are kept until its last
  entry, and counted against ``max_bytes``.
* **Nothing the agent's sandbox does stops grading.** Whatever happens there
  (a missing path, a failing or slow ``tar``, a sandbox that no longer
  answers, an archive that is refused) marks that artifact as not transferred
  and grading continues without it. The outcome is in the score's metadata.
* **A failure in the verifier's sandbox is an error.** Once an artifact has
  been accepted, failing to upload or extract it raises, so a verifier that
  holds part of an artifact never grades. One case is not an error: an
  artifact whose place lies inside an earlier artifact and is taken by what
  that one restored is reported as not transferred.
* **The archive read from the agent's sandbox is never extracted.** The agent
  controls everything in its sandbox, ``tar`` included. ``rebuild_archive``
  reads the members in memory and writes a new archive holding only regular
  files, directories and symbolic links. Nothing is written to host disk.
* **Two kinds of rejection.** A member an ordinary work tree can hold but the
  verifier should not receive is left out and counted: a symbolic link that
  could lead out of the artifact, a hard link to anything but a file
  kept from the same archive, a device or FIFO, and a name over the length
  limits. An archive that contradicts itself or is
  over a cap is refused whole: a repeated name, an absolute or ``..`` name,
  a member below something that is not a directory, a file shorter than its
  header says, a sparse file, an unreadable archive, too many members or
  too many bytes. So is an artifact whose member names take the names kept
  for one scoring call over ``max_bytes``. Every check is made before the
  verifier is touched.
* **Sockets are not packed.** ``tar`` leaves a socket out of the archive it
  writes, so one never reaches ``rebuild_archive`` and is not counted.
* **Kept links stay inside the artifact.** A symbolic link is kept when its
  target is relative, every ``..`` in it comes before the first name, and
  there are no more of them than the link's own directory is levels below
  the artifact's top. The leading steps up end inside the artifact, and from
  there the target only goes down, through real directories or through links
  held to the same rule. The count is right because no member may lie below
  a link, so a link is where its name says.
* **Each step has its own time limit.** Packing and reading share one
  deadline per artifact, which starts when the transfer slot is taken;
  restoring in the verifier has another. Time spent waiting for a slot is
  not counted.
* **Restored files belong to the user that grades.** The archive carries no
  owners; after extraction the tree is given to ``[verifier].user``, or to
  the image's default user when that is not root.
"""

import hashlib
import io
import logging
import shlex
import tarfile
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import PurePosixPath
from typing import Any, Literal
from uuid import uuid4

import anyio
import anyio.to_thread
from inspect_ai.util import (
    ExecResult,
    LimitExceededError,
    OutputLimitExceededError,
    SandboxEnvironment,
    SandboxUserUnsupportedError,
    concurrency,
    override_sandbox_output_limit,
)

from inspect_harbor._harbor.paths import EnvironmentPaths
from inspect_harbor._harbor.sandbox_utils import exec_in_root_dir, write_file_as
from inspect_harbor._harbor.verifier_plan import (
    SKIP_CLAIM_CONFLICT,
    PlannedArtifact,
    path_is_at_or_inside,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_ARTIFACT_BYTES = 100 * 1024 * 1024
"""Default cap on one artifact's uncompressed archive."""

MAX_MEMBERS = 20_000
"""Cap on one artifact's members, directories it implies included."""

MAX_COMPONENT_BYTES = 255
"""Longest name of one file or directory, and of one link-target component."""

MAX_PATH_BYTES = 4000
"""Longest restored path (the artifact's own path included) or link target."""

MAX_DEPTH = 100
"""Deepest member below the artifact's root."""

DEFAULT_COLLECT_DEADLINE_SEC = 600.0
"""Time allowed for packing and reading one artifact in the agent's sandbox."""

MAX_CONCURRENT_TRANSFERS = 4
"""Artifacts that may be in host memory at once, across the eval."""

ArtifactStatus = Literal[
    "ok", "empty", "missing", "failed", "too_large", "refused", "skipped"
]

_CONCURRENCY_NAME = "harbor-artifact-transfer"
_SKIPPED_EXAMPLES = 5
_EXAMPLE_NAME_CHARS = 200
# Exit status of the pack script when the source path does not exist.
_EXIT_MISSING = 44
# Not there as far as a user other than root can see.
_EXIT_NOT_VISIBLE = 45
# The packed file could not be written whole.
_EXIT_NOT_WRITTEN = 46
# Root was asked to pack a path that has a symbolic link above it.
_EXIT_LINK_ABOVE = 47
# The longest member or link name read from an archive. Far above what a
# file system allows, and small enough that taking a name apart is cheap.
_MAX_LONG_NAME_BYTES = 64 * 1024
# How tar ends a warning about a file that changed or went away while it was
# being read; it then exits 1 with the rest of the archive written.
_CHANGED_FILE_WARNINGS = (
    "file changed as we read it",
    "file removed before we read it",
    # A file that got shorter: the member is complete, padded with zeros.
    "padding with zeros",
    # BusyBox tar, for a file that went away, and its closing line.
    "no such file or directory",
    "error exit delayed from previous errors",
)
# How tar ends the line for a socket, which it leaves out of the archive.
_LEFT_OUT_WARNINGS = ("socket ignored",)
_RESTORE_TIMEOUT_SEC = 300
_REMOVE_PACKED_TIMEOUT_SEC = 10
_PACKED_PREFIX = ".inspect-harbor-artifact-"
# Where an archive is staged in the verifier. The directory is emptied before
# the test script runs, so nothing staged can be left behind.
# Tree entries for members that were left out: nothing may sit below the
# first kind; members below the second are left out with it.
_LEFT_OUT = "member that was left out"
_LEFT_OUT_DIR = "directory that was left out"
_STAGED_ARCHIVE = str(EnvironmentPaths().verifier_dir / f"{_PACKED_PREFIX}staged.tar")

# What a command run as root in the agent's sandbox starts with. The agent
# has had the sandbox to itself by then, so the shell is named by its path
# and nothing is looked up through a search path or loader setting that the
# image or the agent chose.
_ROOT_SHELL = "/bin/sh"
_ROOT_ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "LD_PRELOAD": "",
    "LD_LIBRARY_PATH": "",
    "ENV": "",
    "BASH_ENV": "",
}

# Every path reaches these scripts as an argument, never through the shell.

# Packs one artifact to the file ``$4``, cut off after ``$5`` bytes so the
# file is bounded when it is created. A directory is packed from inside
# itself (members ``./...``), as Harbor packs it, so ``exclude`` patterns
# match the same names; anything else is packed by name from its parent. The
# remaining arguments are ``--exclude=`` options. The file is readable by
# the user that packs and by no other, and the script prints that user's
# uid. It exits 46 when ``head`` could not write the file.
_PACK_START = """\
src=$1; parent=$2; name=$3; out=$4; cap=$5; shift 5
umask 077
uid=$(id -u 2>/dev/null); echo "$uid"
"""
_PACK_END = """\
written=$?
status=$(cat "$out.rc" 2>/dev/null || echo 1)
rm -f "$out.rc"
if [ "$written" -ne 0 ]; then exit 46; fi
exit "$status"
"""

# Packing as a user other than root, which follows links in the directories
# above the path: that user reads nothing it could not read anyway.
_PACK_FOLLOWING_LINKS = """\
if [ ! -e "$src" ] && [ ! -L "$src" ]; then exit 45; fi
if [ -d "$src" ] && [ ! -L "$src" ]; then
  { tar -cf - -C "$src" "$@" .; echo $? > "$out.rc"; } | head -c "$cap" > "$out"
else
  { tar -cf - -C "$parent" -- "$name"; echo $? > "$out.rc"; } | head -c "$cap" > "$out"
fi
"""

# Packing as root. Root reads what another user may not, so it packs only a
# path that has no symbolic link above it: a directory that user owns could
# otherwise be swapped for a link to files it cannot read. The script enters
# each directory before it compares where it is with the path it was given,
# so a later swap changes nothing. It asks the ``pwd`` program where it is:
# a shell's own ``pwd`` may answer from the path it was given. The ``x``
# keeps a name's trailing newline in the comparison. It exits 47 when the
# two differ.
_PACK_WITHOUT_LINKS = """\
here() { env pwd -P; echo x; }
if ! cd -P -- "$parent" 2>/dev/null || [ "$(here)" != "$parent
x" ]; then
  if [ ! -e "$src" ] && [ ! -L "$src" ]; then exit 44; fi
  exit 47
fi
if [ ! -e "./$name" ] && [ ! -L "./$name" ]; then exit 44; fi
if [ -d "./$name" ] && [ ! -L "./$name" ]; then
  cd -P -- "./$name" 2>/dev/null || exit 47
  if [ "$(here)" != "${parent%/}/$name
x" ]; then exit 47; fi
  { tar -cf - "$@" .; echo $? > "$out.rc"; } | head -c "$cap" > "$out"
else
  { tar -cf - -- "$name"; echo $? > "$out.rc"; } | head -c "$cap" > "$out"
fi
"""

# Run as the image's default user, which may be root while the agent ran as
# another user: the script packs as its own uid calls for, and as root does
# when ``id`` does not say who it is.
_PACK_SCRIPT = f"""\
{_PACK_START}case "$uid" in
''|0|*[!0-9]*)
{_PACK_WITHOUT_LINKS};;
*)
{_PACK_FOLLOWING_LINKS};;
esac
{_PACK_END}"""

# Run when root was asked for by name.
_ROOT_PACK_SCRIPT = f"{_PACK_START}{_PACK_WITHOUT_LINKS}{_PACK_END}"

# Gives the packed file ``$2`` to the uid ``$1``.
_HAND_OVER_SCRIPT = 'chown -- "$1" "$2"'

# Creates the log directories in the verifier, world-writable as Harbor's
# are, so a test script running as any user can write its reward.
# ``$1`` is ``/logs/verifier``: an image in which that is a symbolic link is
# refused, since the reward would be read from wherever the link leads.
_LOG_DIRS_SCRIPT = """\
if [ -L "$1" ]; then echo "$1 is a symbolic link in the verifier's image" >&2; exit 1; fi
mkdir -p -- "$@" && chmod 777 -- "$@"
"""

# Succeeds when ``$1`` is there, a dangling link included.
_PRESENT_SCRIPT = '[ -e "$1" ] || [ -L "$1" ]'

# Removes everything in the directory ``$1``, hidden names included, with
# the shell alone. A pattern that matches nothing stays as written and names
# no file, which ``rm -f`` accepts. Listing the directory afterwards fails
# where it could not be read, and shows anything that is still there.
_EMPTY_LOOP = """\
status=0
for entry in "$1"/* "$1"/.[!.]* "$1"/..?*; do
  rm -rf -- "$entry" || status=1
done
left=$(ls -A -- "$1") || status=1
if [ -n "$left" ]; then status=1; fi
"""

# Empties the directory ``$1``. A symbolic link is not followed: what it
# points to is left as it is. Anything else that is not a directory is left
# as it is too; a missing path is an error.
_EMPTY_DIR_SCRIPT = f"""\
if [ -L "$1" ]; then exit 0; fi
if [ ! -e "$1" ]; then echo "$1: no such directory" >&2; exit 1; fi
if [ ! -d "$1" ]; then exit 0; fi
{_EMPTY_LOOP}exit "$status"
"""

# Makes ``$1`` an empty directory, replacing anything else found there. A
# directory this creates is made world-writable, as Harbor makes an artifact's
# directory, so a test script running as any user can write in it. One the
# image already had is not made world-writable.
_PREPARE_DIR_SCRIPT = f"""\
if [ -L "$1" ] || {{ [ -e "$1" ] && [ ! -d "$1" ]; }}; then rm -rf -- "$1"; fi
if [ ! -d "$1" ]; then
  mkdir -p -- "$1" && chmod 777 -- "$1"
  exit
fi
{_EMPTY_LOOP}exit "$status"
"""

# Makes the directory ``$1`` again where it is gone, owned by ``$2`` when set.
_REMAKE_DIR_SCRIPT = """\
[ -d "$1" ] && exit 0
mkdir -p -- "$1" || exit 1
if [ -n "$2" ]; then chown "$2" -- "$1" || exit 1; fi
"""

# Clears ``$1``: a directory is emptied and kept, since it may be a mount
# point or the directory the test script starts in; anything else is removed.
_CLEAR_SCRIPT = f"""\
if [ -L "$1" ] || [ ! -d "$1" ]; then rm -rf -- "$1"; exit; fi
{_EMPTY_LOOP}exit "$status"
"""

# Removes ``$1`` and makes sure its parent ``$2`` exists; a parent this
# creates is made world-writable, as above.
_PREPARE_FILE_SCRIPT = """\
if [ ! -d "$2" ]; then mkdir -p -- "$2" && chmod 777 -- "$2" || exit 1; fi
rm -rf -- "$1"
"""

# Extracts the staged archive ``$1`` at ``$2`` without restoring owners
# (``-o``, understood by every tar), removes it whatever happened, then hands
# the restored tree ``$3`` to ``$4`` when set. No mode is widened afterwards:
# the tree belongs to the user the test script runs as.
_EXTRACT_SCRIPT = """\
tar -x -o -f "$1" -C "$2"; status=$?
rm -f -- "$1"
[ "$status" -eq 0 ] || exit "$status"
if [ -n "$4" ]; then chown -R -h "$4" -- "$3" || exit 1; fi
"""


# What one member name kept for the end-of-transfer check is counted as, on
# top of its length: the string and its places in the sets that hold it.
_NAME_COST_BYTES = 400


class VerifierEnvironmentError(RuntimeError):
    """The verifier's sandbox could not be prepared for grading."""


class _PrepareError(VerifierEnvironmentError):
    """An artifact's target could not be made ready, before anything was extracted."""


@dataclass
class ArtifactResult:
    """What happened to one artifact entry.

    Serialised into ``Score.metadata["verifier"]["artifacts"]``.

    Attributes:
        source: The entry's path, in both sandboxes.
        status: ``ok`` (transferred), ``empty`` (an empty directory,
            transferred), ``missing`` (no such path that could be seen in the
            agent's sandbox, or in the verifier for an entry that an earlier
            one was to bring),
            ``failed`` (the agent's sandbox did not produce an archive, or a
            later artifact took the place of this one in the verifier),
            ``too_large`` (over a size or member cap), ``refused`` (the
            archive was not usable, or root was not to pack the path) or
            ``skipped`` (never attempted).
        kind: ``file`` or ``directory`` for a transferred artifact.
        reason: Why the artifact was not transferred, when it was not, as
            one line: it is quoted at the top of the score's explanation.
        detail: The end of the output of the agent's sandbox behind
            ``reason``, as it was written; for the metadata only.
        redundant: A skipped entry that lies inside an earlier entry and is
            in the verifier once that one is restored, so nothing is lost.
        files: Regular files transferred.
        bytes: Their total size.
        sha256: SHA-256 of the archive that was extracted in the verifier;
            unset for an empty directory, which has none.
        skipped_members: Archive members left out of a transferred artifact.
            The verifier then sees the artifact without them.
        skipped_reasons: How many were left out for each reason.
        skipped_examples: The first few of those, as ``name: reason``.
    """

    source: str
    status: ArtifactStatus = "ok"
    kind: Literal["file", "directory"] | None = None
    reason: str | None = None
    detail: str | None = None
    redundant: bool = False
    files: int = 0
    bytes: int = 0
    sha256: str | None = None
    skipped_members: int = 0
    skipped_reasons: dict[str, int] = field(default_factory=dict[str, int])
    skipped_examples: list[str] = field(default_factory=list)

    @property
    def transferred(self) -> bool:
        """Whether the artifact reaches the verifier."""
        return self.status in ("ok", "empty")

    @property
    def incomplete(self) -> bool:
        """Whether the verifier lacks evidence because of this entry.

        So for an entry that did not arrive (unless an earlier entry brought
        its files) and for one that arrived without some of its members.
        """
        if self.transferred:
            return self.skipped_members > 0
        return not self.redundant

    def to_metadata(self) -> dict[str, Any]:
        """The result as plain data, without unset fields."""
        return {
            k: v for k, v in asdict(self).items() if v not in (None, [], {}, 0, False)
        }


@dataclass(frozen=True)
class TransferLimits:
    """Bounds on moving one artifact.

    Attributes:
        max_bytes: Cap on the archive as read, on the sum of its file sizes,
            and on the rebuilt archive. Also the cap on what the member
            names of all of one scoring call's artifacts count as.
        max_members: Cap on the members, directories they imply included.
        max_component_bytes: Longest single name in a path or link target.
        max_path_bytes: Longest restored path or link target.
        max_depth: Deepest member below the artifact's root.
        collect_deadline_sec: Time allowed for packing and reading the
            artifact, from when its transfer slot is taken.
    """

    max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES
    max_members: int = MAX_MEMBERS
    max_component_bytes: int = MAX_COMPONENT_BYTES
    max_path_bytes: int = MAX_PATH_BYTES
    max_depth: int = MAX_DEPTH
    collect_deadline_sec: float = DEFAULT_COLLECT_DEADLINE_SEC


@dataclass(frozen=True)
class VerifierUsers:
    """Who does what in a verifier's sandbox.

    Attributes:
        housekeeping: User for preparing the sandbox: ``None`` (the image's
            default user) when that user is root, so no user switch is
            needed; otherwise ``"root"``.
        owner: ``chown`` owner for restored artifacts, or ``None`` to leave
            them with the housekeeping user: ``[verifier].user`` when set,
            else the default user when it is not root.
    """

    housekeeping: str | None
    owner: str | None


def planned_skips(
    artifacts: Sequence[PlannedArtifact],
) -> list[tuple[PlannedArtifact, str | None, bool]]:
    """Say which of a plan's artifact entries are not transferred, and why.

    Args:
        artifacts: The plan's entries, in order.

    Returns:
        One ``(entry, reason, redundant)`` per entry. ``reason`` is the
        plan's ``skip_reason``, ``None`` for an entry to transfer.
        ``redundant`` is ``True`` when a skipped entry lies inside an earlier
        transferred entry that has no ``exclude`` patterns (for example a
        file below ``/logs/artifacts``, which is always collected): its
        files reach the verifier with that entry. ``transfer_artifacts``
        checks afterwards that the path is there.
    """
    decided: list[tuple[PlannedArtifact, str | None, bool]] = []
    kept: list[PlannedArtifact] = []
    for artifact in artifacts:
        redundant = False
        if artifact.skip_reason is None:
            kept.append(artifact)
        elif artifact.source.startswith("/"):
            path = PurePosixPath(artifact.source)
            redundant = any(
                not earlier.exclude
                and (
                    path == PurePosixPath(earlier.source)
                    or PurePosixPath(earlier.source) in path.parents
                )
                for earlier in kept
            )
        decided.append((artifact, artifact.skip_reason, redundant))
    return decided


async def verifier_users(env: SandboxEnvironment, grader: str | None) -> VerifierUsers:
    """Work out the housekeeping user and artifact owner for a verifier.

    Args:
        env: The verifier's sandbox.
        grader: ``[verifier].user``, or ``None`` when the test script runs as
            the image's default user.

    Raises:
        VerifierEnvironmentError: When the default user cannot be determined.
    """
    try:
        result = await exec_in_root_dir(env, ["sh", "-c", "id -u && id -g"], timeout=60)
    except LimitExceededError:
        raise
    except Exception as exc:
        raise VerifierEnvironmentError(
            f"Could not determine the verifier sandbox's default user: {exc}"
        ) from exc
    ids = result.stdout.split()
    if result.returncode != 0 or len(ids) != 2 or not all(i.isdigit() for i in ids):
        raise VerifierEnvironmentError(
            "Could not determine the verifier sandbox's default user: "
            f"{_tail(result.stderr or result.stdout)}"
        )
    uid, gid = ids
    is_root = uid == "0"
    return VerifierUsers(
        housekeeping=None if is_root else "root",
        owner=grader if grader is not None else None if is_root else f"{uid}:{gid}",
    )


async def prepare_log_dirs(env: SandboxEnvironment, users: VerifierUsers) -> None:
    """Create Harbor's log directories in the verifier's sandbox.

    Raises:
        VerifierEnvironmentError: When they cannot be created.
    """
    paths = EnvironmentPaths()
    await _housekeeping(
        env,
        _LOG_DIRS_SCRIPT,
        [str(paths.verifier_dir), str(paths.agent_dir), str(paths.artifacts_dir)],
        users.housekeeping,
        "create the log directories",
    )


async def empty_verifier_dir(env: SandboxEnvironment, users: VerifierUsers) -> None:
    """Empty ``/logs/verifier``, so the reward is the one the test script writes.

    Raises:
        VerifierEnvironmentError: When it cannot be emptied.
    """
    await _housekeeping(
        env,
        _EMPTY_DIR_SCRIPT,
        [str(EnvironmentPaths().verifier_dir)],
        users.housekeeping,
        "empty /logs/verifier",
    )


async def remake_directory(
    env: SandboxEnvironment, path: str, users: VerifierUsers
) -> None:
    """Make the directory ``path`` in the verifier again where it is gone.

    Raises:
        VerifierEnvironmentError: When the directory cannot be made or
            handed to its owner.
    """
    await _housekeeping(
        env,
        _REMAKE_DIR_SCRIPT,
        [path, users.owner or ""],
        users.housekeeping,
        f"make the directory {path} again",
    )


async def transfer_artifacts(
    agent: SandboxEnvironment,
    verifier: SandboxEnvironment,
    artifacts: Sequence[PlannedArtifact],
    limits: TransferLimits,
    users: VerifierUsers,
    workdir: str | None = None,
) -> list[ArtifactResult]:
    """Move a plan's artifacts from the agent's sandbox into the verifier's.

    One artifact at a time, in plan order. Never raises for anything the
    agent's sandbox does; see the module docstring.

    Putting an artifact in place can remove ``workdir`` when it lies inside
    the artifact. A provider may write files from there, so such an
    artifact's archive is staged before its place is emptied, and the
    directory is made again afterwards where that can be done.

    Args:
        agent: The agent's sandbox.
        verifier: The verifier's sandbox, already running.
        artifacts: The plan's artifact entries.
        limits: Size, member, name and time bounds.
        users: From ``verifier_users``.
        workdir: The directory the verifier's image starts commands in, when
            it is known and is not ``/``.

    Returns:
        One result per planned artifact, in plan order.

    Raises:
        VerifierEnvironmentError: When an accepted artifact cannot be
            restored in the verifier's sandbox.
    """
    results: list[ArtifactResult] = []
    # Sources whose content in the verifier came from the agent's sandbox,
    # in the order they were put there.
    restored: list[PurePosixPath] = []
    # What each transferred entry must still have in the verifier at the
    # end (its files, links and empty directories), by the entry's place in
    # ``results`` (two entries may name one source), and every name the
    # artifacts have in the verifier now, directories included. An entry
    # put in place or cleared takes out the names at its path. What each
    # entry lost is read off after the last one, so the order of the
    # entries does not matter.
    members: dict[int, frozenset[str]] = {}
    held: set[str] = set()
    # For each name now missing: the source of the entry that took it, and
    # whether that entry was not transferred and only had its place cleared.
    taken_by: dict[str, tuple[str, bool]] = {}
    # For an earlier entry whose whole place a later one took: that one's
    # source, whether the earlier entry's path was there straight after, and
    # whether the later one only had its place cleared.
    replaced: dict[int, tuple[str, bool, bool]] = {}
    planned = planned_skips(artifacts)
    # Whether each entry counted as part of an earlier one was there when an
    # entry that contains it had just been put in place.
    arrived: dict[str, bool] = {}
    # The names are kept until the last entry, and a task may list any
    # number of entries: what they cost in all is capped like one archive.
    names_cost = 0
    for artifact, skip_reason, redundant in planned:
        if skip_reason is not None:
            result = ArtifactResult(
                source=artifact.source,
                status="skipped",
                reason=skip_reason,
                redundant=redundant,
            )
            source = PurePosixPath(artifact.source)
            # An entry that loses its destination to an earlier one is not
            # moved, and like any entry that does not arrive it leaves no
            # copy from the verifier's image to be graded. What the agent's
            # other artifacts put at, above or below the path stays.
            if skip_reason == SKIP_CLAIM_CONFLICT and not any(
                r == source or r in source.parents or source in r.parents
                for r in restored
            ):
                await _clear_target(verifier, artifact.source, users)
                if workdir is not None and path_is_at_or_inside(
                    workdir, artifact.source
                ):
                    with suppress(VerifierEnvironmentError):
                        await remake_directory(verifier, workdir, users)
        else:
            source = PurePosixPath(artifact.source)
            # What an earlier artifact restored above this one came from the
            # agent's sandbox, and may stand in this one's way.
            below = next((r for r in restored if r in source.parents), None)
            holds_start = workdir is not None and path_is_at_or_inside(
                workdir, artifact.source
            )
            result, brought = await _transfer_one(
                agent,
                verifier,
                artifact,
                limits,
                users,
                below,
                holds_start,
                limits.max_bytes - names_cost,
            )
            if brought is not None and result.transferred:
                names_cost += _names_cost(brought, artifact.source)
            if brought is not None:
                only_cleared = not result.transferred
                # Its place was emptied first: whatever earlier entries had
                # at or below it is gone unless this one brought it too.
                top = str(source).strip("/")
                was_held = top in held
                if result.transferred:
                    # The archive need not name the artifact's own path.
                    brought |= {top}
                for name in _names_at(held, source):
                    held.discard(name)
                    taken_by[name] = (artifact.source, only_cleared)
                held |= brought
                # A directory that is cleared is emptied and kept.
                if only_cleared and was_held:
                    if await _present(verifier, artifact.source, users):
                        brought = frozenset({top})
                        held.add(top)
                for name in brought:
                    taken_by.pop(name, None)
                # Looked at now: the working directory, made again below,
                # may lie at the same path without having come from the
                # agent.
                for place in members:
                    earlier = PurePosixPath(results[place].source)
                    if source == earlier or source in earlier.parents:
                        replaced[place] = (
                            artifact.source,
                            await _present(verifier, str(earlier), users),
                            only_cleared,
                        )
                for other, _, part_of_another in planned:
                    inside = PurePosixPath(other.source)
                    if part_of_another and (
                        source == inside or source in inside.parents
                    ):
                        # A place that was only cleared brought nothing.
                        arrived[other.source] = result.transferred and await _present(
                            verifier, other.source, users
                        )
                restored = [
                    r for r in restored if not (r == source or source in r.parents)
                ]
            if workdir is not None and holds_start:
                with suppress(VerifierEnvironmentError):
                    await remake_directory(verifier, workdir, users)
            if result.transferred:
                restored.append(source)
                members[len(results)] = _leaves(
                    brought or frozenset(), result.status == "empty"
                )
        results.append(result)
    # What a later entry took from an earlier one and did not bring back is
    # lost, whichever of the two contains the other.
    for place, had in members.items():
        earlier = results[place]
        gone = sorted(name for name in had if name not in held)
        by, there, by_cleared = replaced.get(place, (None, True, False))
        if (
            not gone
            and there
            and (by is None or await _present(verifier, earlier.source, users))
        ):
            continue
        what = (
            f"{len(gone)} of its {len(had)} members were removed"
            if 0 < len(gone) < len(had)
            else "removed"
        )
        taker, only_cleared = taken_by[gone[0]] if gone else (by, by_cleared)
        how = (
            f"the place of a later entry that was not transferred, {taker}, was cleared"
            if only_cleared
            else f"a later entry replaced what was at {taker}"
        )
        _not_transferred(earlier, "failed", f"{what} from the verifier when {how}")
    # An entry counted as part of an earlier one must be there with it.
    for result in results:
        if result.redundant and not (
            arrived.get(result.source, False)
            and await _present(verifier, result.source, users)
        ):
            result.redundant = False
            _not_transferred(result, "missing", "not in the artifact that contains it")
    for result in results:
        _log_result(result)
    return results


def rebuild_archive(
    raw: bytes, *, root: str, limits: TransferLimits, give_up_at: float | None = None
) -> tuple[bytes | None, ArtifactResult]:
    """Rebuild an archive read from the agent's sandbox into one safe to extract.

    ``raw`` is untrusted. It must be an uncompressed tar archive of the
    artifact at ``root``: either a directory packed from inside itself (first
    member ``.``) or a regular file packed by name. The members are read in
    memory, in order, into a tree, and a new archive is written from that
    tree with member names relative to ``/``. A directory artifact's own
    entry is left out, so extracting keeps the target directory's mode.

    A member is left out, counted in ``skipped_members`` and by reason in
    ``skipped_reasons``, which marks the result incomplete, when it is:

    * a symbolic link whose target is absolute, steps up past the artifact's
      top, has a ``..`` after a name, or is over a length limit;
    * a hard link to anything but a regular file kept earlier from this
      archive, a device, a FIFO or any other special file;
    * named with a component over ``max_component_bytes``, a restored path
      over ``max_path_bytes``, or more than ``max_depth`` components.

    A hard link to a regular file kept earlier from this archive (a second
    name for it) becomes a regular file with the same content and mode. It
    counts toward the size and member limits like any other file, and
    nothing is left out for it.

    The whole artifact is refused (``None`` is returned for the archive)
    when the archive cannot be read, does not start with the artifact
    itself, names a member twice, names one with an absolute path, a ``..``
    component or a NUL, puts one below something that is not a directory,
    holds a sparse file or a file shorter than its header says, has a member
    header that cannot be read, does not end with an end-of-archive marker,
    or is over ``max_bytes`` or
    ``max_members``.

    Kept members are owned by uid and gid 0, and their modes lose the setuid,
    setgid and sticky bits and group and other write permission.

    Args:
        raw: The archive as read from the agent's sandbox.
        root: The artifact's absolute path.
        limits: Size, member and name limits.
        give_up_at: A ``time.monotonic()`` reading after which the archive
            is refused, checked before each member. A caller that runs this
            in a thread cannot stop it any other way.

    Returns:
        The rebuilt archive (or ``None``) and what happened.
    """
    result = ArtifactResult(source=root)
    base = root.strip("/")
    if not base:
        return None, _not_transferred(result, "refused", "is the filesystem root")
    if len(raw) > limits.max_bytes:
        return None, _not_transferred(
            result, "too_large", f"archive is over {limits.max_bytes} bytes"
        )
    try:
        unsupported, members_end = _unsupported_header(raw)
    except Exception as exc:
        unsupported, members_end = (
            f"not a readable tar archive ({type(exc).__name__})",
            0,
        )
    if unsupported is not None:
        return None, _not_transferred(result, "refused", unsupported)
    prefix_bytes = len(base.encode("utf-8", "surrogateescape")) + 1

    out = io.BytesIO()
    # Every name the archive has used, kept or not, by path below the root.
    tree: dict[tuple[str, ...], str] = {}
    # Kept regular files: offset of the content in ``out``, its size, the mode.
    kept_files: dict[tuple[str, ...], tuple[int, int, int]] = {}
    total_size = 0
    seen = 0

    def skip(name: str, reason: str) -> None:
        result.skipped_members += 1
        result.skipped_reasons[reason] = result.skipped_reasons.get(reason, 0) + 1
        if len(result.skipped_examples) < _SKIPPED_EXAMPLES:
            result.skipped_examples.append(f"{name[:_EXAMPLE_NAME_CHARS]!r}: {reason}")

    def refuse(reason: str) -> tuple[None, ArtifactResult]:
        return None, _not_transferred(result, "refused", reason)

    def too_large(reason: str) -> tuple[None, ArtifactResult]:
        return None, _not_transferred(result, "too_large", reason)

    try:
        with (
            # "r:" reads an uncompressed archive only.
            tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as src,
            tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as dst,
        ):
            for member in src:
                if give_up_at is not None and time.monotonic() > give_up_at:
                    return refuse("the archive took too long to read")
                seen += 1
                if seen > limits.max_members:
                    return too_large(
                        f"archive has more than {limits.max_members} members"
                    )
                path = _member_path(member.name)

                if seen == 1:
                    # The archive itself says whether the artifact is a file
                    # or a directory; the agent's sandbox is not asked.
                    if path == () and member.isdir():
                        result.kind = "directory"
                        tree[()] = "dir"
                        continue
                    if (
                        path == (PurePosixPath(base).name,)
                        and member.isreg()
                        and not member.issparse()
                    ):
                        result.kind = "file"
                        path = ()
                    elif path == (PurePosixPath(base).name,) and member.issym():
                        # Packed as the link it is, and not followed: what it
                        # points to may be something only root can read.
                        return refuse("the artifact's path is a symbolic link")
                    else:
                        return refuse(
                            "the archive does not start with the artifact as a "
                            "regular file or directory"
                        )
                elif result.kind == "file":
                    return refuse("a file artifact's archive has a second member")

                if path is None:
                    return refuse(
                        "a member name is absolute or has an empty, '.' or '..' "
                        "component"
                    )
                if seen > 1 and path in tree:
                    return refuse("a member name is repeated")
                blocker = _non_directory_ancestor(tree, path, limits.max_depth)
                if blocker == _LEFT_OUT_DIR:
                    tree[path] = _LEFT_OUT_DIR if member.isdir() else _LEFT_OUT
                    skip(member.name, "below a directory that was left out")
                    continue
                if blocker is not None:
                    return refuse(f"a member is below a {blocker}")

                long_name = _name_over_limits(path, prefix_bytes, limits)
                if long_name is not None:
                    # Ancestors are looked up to ``max_depth`` only, so a
                    # deeper name is not remembered.
                    if len(path) <= limits.max_depth:
                        tree[path] = _LEFT_OUT_DIR if member.isdir() else _LEFT_OUT
                    skip(member.name, long_name)
                    continue

                info = tarfile.TarInfo("/".join((base, *path)))
                info.mtime = _safe_mtime(member.mtime)
                data: bytes | None = None
                if member.issparse():
                    return refuse("a member is a sparse file")
                if member.isreg():
                    if member.size < 0:
                        return refuse("a member has a negative size")
                    total_size += member.size
                    if total_size > limits.max_bytes:
                        return too_large(
                            f"file sizes add up to over {limits.max_bytes} bytes"
                        )
                    try:
                        extracted = src.extractfile(member)
                        data = extracted.read(member.size + 1) if extracted else b""
                    except tarfile.TarError:
                        data = None
                    if data is None or len(data) != member.size:
                        return refuse("a member is shorter than its header says")
                    info.type = tarfile.REGTYPE
                    info.size = member.size
                    info.mode = (member.mode & 0o755) | 0o400
                    kind = "file"
                elif member.isdir():
                    info.type = tarfile.DIRTYPE
                    info.mode = (member.mode & 0o755) | 0o700
                    kind = "dir"
                elif member.issym():
                    bad_link = _link_problem(member.linkname, len(path) - 1, limits)
                    if bad_link is not None:
                        tree[path] = _LEFT_OUT
                        skip(member.name, bad_link)
                        continue
                    info.type = tarfile.SYMTYPE
                    info.linkname = member.linkname
                    info.mode = 0o777
                    kind = "symbolic link"
                elif member.islnk():
                    # A second name for a file. When that file is one this
                    # archive already gave us, the name gets a copy of it;
                    # a link to anything else has nothing to stand for.
                    # A kept file's name is within the limits, so a longer
                    # link name is not looked at.
                    linked = (
                        kept_files.get(_member_path(member.linkname) or ())
                        if len(member.linkname) <= limits.max_path_bytes
                        else None
                    )
                    if linked is None:
                        tree[path] = _LEFT_OUT
                        skip(member.name, "hard link to something not transferred")
                        continue
                    start, size, mode = linked
                    total_size += size
                    if total_size > limits.max_bytes:
                        return too_large(
                            f"file sizes add up to over {limits.max_bytes} bytes"
                        )
                    with out.getbuffer() as written:
                        data = bytes(written[start : start + size])
                    info.type = tarfile.REGTYPE
                    info.size = size
                    info.mode = mode
                    kind = "file"
                else:
                    tree[path] = _LEFT_OUT
                    skip(member.name, "not a file, directory or symbolic link")
                    continue

                # Parents the archive never listed become plain directories.
                for depth in range(1, len(path)):
                    parent = path[:depth]
                    if parent not in tree:
                        tree[parent] = "dir"
                        parent_info = tarfile.TarInfo("/".join((base, *parent)))
                        parent_info.type = tarfile.DIRTYPE
                        parent_info.mode = 0o755
                        dst.addfile(parent_info)
                tree[path] = kind
                if len(tree) > limits.max_members:
                    return too_large(
                        f"archive has more than {limits.max_members} members"
                    )
                dst.addfile(info, io.BytesIO(data) if data is not None else None)
                if data is not None:
                    result.files += 1
                    result.bytes += len(data)
                    # Where the file's bytes are in the new archive: they end it.
                    padded = -(-len(data) // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE
                    kept_files[path] = (out.tell() - padded, len(data), info.mode)
                if out.tell() > limits.max_bytes:
                    return too_large(
                        f"rebuilt archive is over {limits.max_bytes} bytes"
                    )
            # ``tarfile`` ends quietly at a header it cannot read (a wrong
            # checksum, a field that is not a number) once it has read one
            # member. The members after it would be lost without a word.
            if src.offset != members_end:
                return refuse("a member's header is damaged")
    except Exception as exc:
        # The archive is the agent's: whatever reading it raises, it is refused.
        return refuse(f"not a readable tar archive ({type(exc).__name__})")

    if seen == 0:
        return refuse("the archive is empty")
    if out.tell() > limits.max_bytes:
        return too_large(f"rebuilt archive is over {limits.max_bytes} bytes")
    kept = sum(1 for kind in tree.values() if kind not in (_LEFT_OUT, _LEFT_OUT_DIR))
    archive = out.getvalue()
    if result.kind == "directory" and kept == 1:
        # Nothing to extract: the target is only emptied.
        result.status = "empty"
    else:
        result.sha256 = hashlib.sha256(archive).hexdigest()
    return archive, result


def describe_incomplete(results: Sequence[ArtifactResult]) -> str | None:
    """One line naming the artifacts the verifier did not get whole, if any."""
    lacking = [r for r in results if r.incomplete and not r.transferred]
    partial = [r for r in results if r.incomplete and r.transferred]
    parts: list[str] = []
    if lacking:
        listed = "; ".join(
            f"{shlex.quote(r.source)} ({r.status}: {r.reason})" for r in lacking
        )
        parts.append(
            f"{len(lacking)} of {len(results)} artifact entries did not reach "
            f"the verifier: {listed}"
        )
    if partial:
        listed = "; ".join(
            f"{shlex.quote(r.source)} ({_count_by_reason(r.skipped_reasons)})"
            for r in partial
        )
        parts.append(
            f"{len(partial)} of {len(results)} artifact entries reached the "
            f"verifier with members left out: {listed}"
        )
    return f"Evidence incomplete: {'. '.join(parts)}" if parts else None


def _count_by_reason(reasons: dict[str, int]) -> str:
    return ", ".join(f"{count} {reason}" for reason, count in sorted(reasons.items()))


async def _transfer_one(
    agent: SandboxEnvironment,
    verifier: SandboxEnvironment,
    artifact: PlannedArtifact,
    limits: TransferLimits,
    users: VerifierUsers,
    below: PurePosixPath | None = None,
    stage_first: bool = False,
    names_budget: int | None = None,
) -> tuple[ArtifactResult, frozenset[str] | None]:
    """Move one artifact, holding a transfer slot from the first byte to the last.

    ``below`` is the source of an earlier artifact that this one lies
    inside, if any. Its restored content is the agent's, so a target
    that cannot be made ready there is reported for this artifact and does
    not stop grading.

    ``names_budget`` is what the names of this artifact's members may still
    count as, by ``_names_cost``. An artifact over it is not transferred,
    like one whose archive is over a cap.

    Returns:
        The result, and the names of the members now at the artifact's place
        in the verifier: none after it was cleared, and ``None`` when the
        place was left as it was.
    """
    async with concurrency(_CONCURRENCY_NAME, MAX_CONCURRENT_TRANSFERS):
        # The clock starts here, so time spent waiting for the slot is free.
        deadline = anyio.current_time() + limits.collect_deadline_sec
        archive, result = await _collect_one(
            agent, artifact.source, artifact.exclude, limits, deadline
        )
        names: frozenset[str] = frozenset()
        if archive is not None:
            names = await anyio.to_thread.run_sync(_member_names, archive)
            if (
                names_budget is not None
                and _names_cost(names, artifact.source) > names_budget
            ):
                archive = None
                result = _not_transferred(
                    result,
                    "too_large",
                    "the names of the members moved for this scoring call "
                    f"take over {limits.max_bytes} bytes with this entry's",
                )
        if archive is None:
            # The verifier's image may hold its own copy of the path. That
            # is not the agent's work and must not be graded as if it were
            # (maintainer decision, 2026-12-29). Inside an earlier artifact
            # the content is the agent's, and stays.
            if below is not None:
                return result, None
            with anyio.move_on_after(_RESTORE_TIMEOUT_SEC) as scope:
                await _clear_target(verifier, result.source, users)
            if scope.cancelled_caught:
                raise VerifierEnvironmentError(
                    f"Clearing the place of artifact {result.source} in the "
                    f"verifier sandbox did not finish within "
                    f"{_RESTORE_TIMEOUT_SEC} seconds"
                )
            return result, frozenset()
        with anyio.move_on_after(_RESTORE_TIMEOUT_SEC) as scope:
            try:
                await _restore_one(verifier, result, archive, users, stage_first)
            except _PrepareError as exc:
                if below is None:
                    raise
                failed = _not_transferred(
                    result,
                    "failed",
                    f"its place in the verifier is taken by content of {below}",
                    str(exc),
                )
                return failed, None
        if scope.cancelled_caught:
            raise VerifierEnvironmentError(
                f"Restoring artifact {result.source} in the verifier sandbox did "
                f"not finish within {_RESTORE_TIMEOUT_SEC} seconds"
            )
        return result, names


def _name_cost(name: str) -> int:
    """What a kept member name is counted as, in bytes.

    A string with a character outside ASCII may take four bytes a character.
    """
    return len(name) * (1 if name.isascii() else 4) + _NAME_COST_BYTES


def _names_cost(names: frozenset[str], source: str) -> int:
    """What an artifact's member names and its own path are counted as."""
    top = source.strip("/")
    return sum(_name_cost(name) for name in names | {top})


def _names_at(held: set[str], source: PurePosixPath) -> list[str]:
    """The names in ``held`` that are ``source`` or lie below it."""
    top = str(source).strip("/")
    return [name for name in held if name == top or name.startswith(f"{top}/")]


def _member_names(archive: bytes) -> frozenset[str]:
    """Names of everything a rebuilt archive puts in the verifier."""
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        return frozenset(member.name for member in tar)


def _leaves(names: frozenset[str], empty: bool) -> frozenset[str]:
    """The names an entry must keep: all but directories that hold something.

    A directory with something below it is there for as long as that is. An
    entry whose status is ``empty`` brought no evidence to keep.
    """
    if empty:
        return frozenset()
    parents = {str(parent) for name in names for parent in PurePosixPath(name).parents}
    return frozenset(name for name in names if name not in parents)


async def _collect_one(
    agent: SandboxEnvironment,
    source: str,
    exclude: Sequence[str],
    limits: TransferLimits,
    deadline: float,
) -> tuple[bytes | None, ArtifactResult]:
    """Pack, read and rebuild one artifact. Never raises for the agent's side."""
    result = ArtifactResult(source=source)
    # Every packed file, with the user that wrote it and so can remove it.
    packed: list[tuple[str, str | None]] = []
    outcome: tuple[bytes | None, ArtifactResult] | None = None
    try:
        with anyio.move_on_after(max(deadline - anyio.current_time(), 0)):
            outcome = await _pack_and_rebuild(
                agent, source, exclude, limits, packed, deadline
            )
    except LimitExceededError:
        raise
    except OutputLimitExceededError:
        outcome = (
            None,
            _not_transferred(
                result, "too_large", f"archive is over {limits.max_bytes} bytes"
            ),
        )
    except Exception as exc:
        # The agent's sandbox failing (or being made to fail) is a result,
        # not an error: the verifier still grades, without this artifact.
        outcome = (
            None,
            _not_transferred(
                result,
                "failed",
                f"{type(exc).__name__}: {_one_line(str(exc))}",
                detail=_tail(str(exc)),
            ),
        )
    finally:
        for path, user in packed:
            await _remove_packed(agent, path, user)
    if outcome is None:
        outcome = (
            None,
            _not_transferred(
                result,
                "failed",
                "packing and reading did not finish within "
                f"{limits.collect_deadline_sec:g} seconds",
            ),
        )
    return outcome


async def _pack_and_rebuild(
    agent: SandboxEnvironment,
    source: str,
    exclude: Sequence[str],
    limits: TransferLimits,
    packed: list[tuple[str, str | None]],
    deadline: float,
) -> tuple[bytes | None, ArtifactResult]:
    """Pack as the default user; as root when that user may not read it all.

    A user switch is not available in every sandbox, so root is tried only
    after the default user was refused a file, or could not see the path.
    When root cannot be used, fails too, or finds a symbolic link above the
    path, the first attempt's outcome stands. A default user that is root
    itself packs as root does, and an artifact with a symbolic link above it
    is then refused.
    """
    result = ArtifactResult(source=source)
    packing, raw = await _pack(agent, source, exclude, limits, packed, deadline, None)
    if packing.returncode == _EXIT_NOT_VISIBLE or (
        raw is not None and _failed(packing) and _permission_denied(packing)
    ):
        default_uid = packing.stdout.strip()
        try:
            as_root = await _pack(
                agent,
                source,
                exclude,
                limits,
                packed,
                deadline,
                "root",
                reader=default_uid if default_uid.isdigit() else None,
            )
        except LimitExceededError:
            raise
        except Exception as exc:  # e.g. the sandbox cannot switch user
            logger.debug("Could not pack %s as root: %s", source, exc)
        else:
            if as_root[0].returncode == _EXIT_MISSING or not _failed(as_root[0]):
                packing, raw = as_root

    if packing.returncode == _EXIT_LINK_ABOVE:
        return None, _not_transferred(
            result,
            "refused",
            "a directory above the path is a symbolic link, and root does not "
            "pack through one",
        )
    if packing.returncode in (_EXIT_MISSING, _EXIT_NOT_VISIBLE):
        return None, _not_transferred(
            result,
            "missing",
            "no such path"
            if packing.returncode == _EXIT_MISSING
            else "no such path that the default user can see",
        )
    if packing.returncode == _EXIT_NOT_WRITTEN:
        return None, _not_transferred(
            result,
            "failed",
            "the archive could not be written in the agent's sandbox: "
            f"{_one_line(packing.stderr)}",
            detail=_tail(packing.stderr),
        )
    if raw is None:
        return None, _not_transferred(
            result, "too_large", f"archive is over {limits.max_bytes} bytes"
        )
    if _failed(packing):
        return None, _not_transferred(
            result,
            "failed",
            f"tar exited {packing.returncode}: {_one_line(packing.stderr)}",
            detail=_tail(packing.stderr),
        )

    give_up_at = time.monotonic() + max(0.0, deadline - anyio.current_time())

    def rebuild() -> tuple[bytes | None, ArtifactResult]:
        return rebuild_archive(raw, root=source, limits=limits, give_up_at=give_up_at)

    return await anyio.to_thread.run_sync(rebuild)


async def _pack(
    agent: SandboxEnvironment,
    source: str,
    exclude: Sequence[str],
    limits: TransferLimits,
    packed: list[tuple[str, str | None]],
    deadline: float,
    user: str | None,
    reader: str | None = None,
) -> tuple[ExecResult[str], bytes | None]:
    """Pack ``source`` as ``user`` and read the archive back.

    The archive is read as the user that packed it. Where the provider's
    file API cannot read as root, an archive packed as root is given to the
    uid ``reader`` and read as the default user.

    Returns:
        The packing command's result and the archive: empty when the command
        said the path is missing or has a link above it, ``None`` when it is
        over ``max_bytes``.
    """
    target = f"/tmp/{_PACKED_PREFIX}{uuid4().hex}.tar"
    packed.append((target, user))
    path = PurePosixPath(source)
    excludes = [f"--exclude={pattern}" for pattern in exclude]
    if path == PurePosixPath(target).parent:
        # The packed file is written inside this artifact; leave it out.
        excludes.append(f"--exclude=./{_PACKED_PREFIX}*")
    packing = await exec_in_root_dir(
        agent,
        [
            _ROOT_SHELL if user == "root" else "sh",
            "-c",
            _ROOT_PACK_SCRIPT if user == "root" else _PACK_SCRIPT,
            "sh",
            source,
            str(path.parent),
            path.name,
            target,
            str(limits.max_bytes + 1),
            *excludes,
        ],
        env_vars=_ROOT_ENV if user == "root" else None,
        user=user,
        timeout=max(1, int(deadline - anyio.current_time())),
        timeout_retry=False,
    )
    if packing.returncode in (_EXIT_MISSING, _EXIT_NOT_VISIBLE, _EXIT_LINK_ABOVE):
        return packing, b""

    # The packed file was cut off one byte past the cap, so reading within
    # this limit tells an artifact at the cap from one over it.
    with override_sandbox_output_limit(limits.max_bytes + 1, "read_file"):
        try:
            if user is None:
                raw = await agent.read_file(target, text=False)
            else:
                raw = await agent.read_file(target, text=False, user=user)
        except SandboxUserUnsupportedError:
            if reader is None:
                raise
            handed_over = await exec_in_root_dir(
                agent,
                [_ROOT_SHELL, "-c", _HAND_OVER_SCRIPT, "sh", reader, target],
                env_vars=_ROOT_ENV,
                user=user,
                timeout=max(1, int(deadline - anyio.current_time())),
                timeout_retry=False,
            )
            if handed_over.returncode != 0:
                raise
            raw = await agent.read_file(target, text=False)
    return packing, None if len(raw) > limits.max_bytes else raw


def _failed(packing: ExecResult[str]) -> bool:
    """Whether ``tar`` failed, other than by files changing as it read them."""
    return packing.returncode != 0 and not _only_changed_file_warnings(packing)


def _permission_denied(packing: ExecResult[str]) -> bool:
    return "permission denied" in packing.stderr.lower()


async def _remove_packed(
    agent: SandboxEnvironment, packed: str, user: str | None
) -> None:
    """Delete a packed archive from the agent's sandbox, whatever happened."""
    with anyio.CancelScope(shield=True):
        with anyio.move_on_after(_REMOVE_PACKED_TIMEOUT_SEC):
            try:
                await exec_in_root_dir(
                    agent,
                    [
                        _ROOT_SHELL if user == "root" else "sh",
                        "-c",
                        'rm -f -- "$@"',
                        "sh",
                        packed,
                        f"{packed}.rc",
                    ],
                    env_vars=_ROOT_ENV if user == "root" else None,
                    user=user,
                    timeout=_REMOVE_PACKED_TIMEOUT_SEC,
                    timeout_retry=False,
                )
            except Exception as exc:
                logger.debug(
                    "Could not remove %s from the agent's sandbox: %s", packed, exc
                )


async def _clear_target(
    verifier: SandboxEnvironment, target: str, users: VerifierUsers
) -> None:
    """Clear what the verifier holds at the place of an artifact that did not arrive.

    A directory is emptied and kept; anything else is removed.

    Raises:
        VerifierEnvironmentError: When it cannot be cleared.
    """
    await _housekeeping(
        verifier,
        _CLEAR_SCRIPT,
        [target],
        users.housekeeping,
        f"clear {target}",
    )


async def _present(
    verifier: SandboxEnvironment, path: str, users: VerifierUsers
) -> bool:
    """Whether ``path`` exists in the verifier.

    Raises:
        VerifierEnvironmentError: When the verifier cannot be asked.
    """
    try:
        result = await exec_in_root_dir(
            verifier,
            ["sh", "-c", _PRESENT_SCRIPT, "sh", path],
            user=users.housekeeping,
            timeout=_RESTORE_TIMEOUT_SEC,
        )
    except LimitExceededError:
        raise
    except Exception as exc:
        raise VerifierEnvironmentError(
            f"Could not look for {path} in the verifier sandbox: {exc}"
        ) from exc
    return result.returncode == 0


async def _restore_one(
    verifier: SandboxEnvironment,
    result: ArtifactResult,
    archive: bytes,
    users: VerifierUsers,
    stage_first: bool = False,
) -> None:
    """Empty the artifact's target in the verifier and extract the archive there.

    With ``stage_first`` the archive is uploaded before the target is
    emptied: the target holds the image's working directory, which a
    provider may write files from.

    Raises:
        VerifierEnvironmentError: When any step fails. The target may then
            hold part of the artifact, so the verifier must not grade.
    """
    target = result.source

    async def stage() -> None:
        try:
            await write_file_as(verifier, _STAGED_ARCHIVE, archive, users.housekeeping)
        except LimitExceededError:
            raise
        except Exception as exc:
            raise VerifierEnvironmentError(
                f"Could not upload artifact {target} to the verifier sandbox: {exc}"
            ) from exc

    if stage_first and result.status != "empty":
        await stage()
    try:
        if result.kind == "directory":
            await _housekeeping(
                verifier,
                _PREPARE_DIR_SCRIPT,
                [target],
                users.housekeeping,
                f"prepare {target}",
            )
        else:
            await _housekeeping(
                verifier,
                _PREPARE_FILE_SCRIPT,
                [target, str(PurePosixPath(target).parent)],
                users.housekeeping,
                f"prepare {target}",
            )
    except VerifierEnvironmentError as exc:
        raise _PrepareError(str(exc)) from exc
    if result.status == "empty":
        return
    if not stage_first:
        await stage()
    await _housekeeping(
        verifier,
        _EXTRACT_SCRIPT,
        [_STAGED_ARCHIVE, "/", target, users.owner or ""],
        users.housekeeping,
        f"extract artifact {target}",
    )


async def _housekeeping(
    env: SandboxEnvironment,
    script: str,
    args: Sequence[str],
    user: str | None,
    doing: str,
) -> None:
    """Run a shell script in the verifier, raising if it fails.

    It is run from ``/``: preparing a target may remove the image's working
    directory until the archive puts it back, and a command cannot start in
    a directory that is gone.
    """
    try:
        result = await exec_in_root_dir(
            env,
            ["sh", "-c", script, "sh", *args],
            user=user,
            timeout=_RESTORE_TIMEOUT_SEC,
        )
    except LimitExceededError:
        raise
    except Exception as exc:
        raise VerifierEnvironmentError(
            f"Could not {doing} in the verifier sandbox: {exc}"
        ) from exc
    if result.returncode != 0:
        hint = (
            " The verifier's image must provide `tar`."
            if result.returncode == 127 and "tar " in script
            else ""
        )
        raise VerifierEnvironmentError(
            f"Could not {doing} in the verifier sandbox (exit "
            f"{result.returncode}): {_tail(result.stderr)}{hint}"
        )


def _not_transferred(
    result: ArtifactResult,
    status: ArtifactStatus,
    reason: str,
    detail: str | None = None,
) -> ArtifactResult:
    """Mark ``result`` as a whole artifact that does not reach the verifier."""
    result.status = status
    result.reason = reason
    result.detail = detail
    result.files = 0
    result.bytes = 0
    result.sha256 = None
    return result


def _log_result(result: ArtifactResult) -> None:
    if result.redundant:
        return
    if result.status == "missing":
        logger.info(
            "Artifact %s is not in the agent's sandbox: %s",
            result.source,
            result.reason,
        )
    elif not result.transferred:
        logger.warning(
            "Artifact %s is not transferred to the verifier (%s): %s",
            result.source,
            result.status,
            result.reason,
        )
    elif result.skipped_members:
        logger.warning(
            "Artifact %s: %d archive members were left out, e.g. %s",
            result.source,
            result.skipped_members,
            result.skipped_examples[0],
        )


def _unsupported_header(raw: bytes) -> tuple[str | None, int]:
    """Why an archive is not read at all, and where its members end.

    The reason is ``None`` for an archive that can be read; the offset is
    then that of the end-of-archive marker.

    Walks the member headers without reading any member. Only what plain
    ``tar -cf`` writes in the GNU and ustar formats is let through: pax
    headers, sparse members, a run of more than two long-name headers and a
    name over ``_MAX_LONG_NAME_BYTES`` are not, because reading them costs
    time and memory out of proportion to the archive's size. A header whose
    extent is not certain (a size that is negative or not a number, or an
    old-style directory entry that claims data) is refused too, so that
    nothing ``tarfile`` would read as a header is stepped over here as data.

    The members must be followed by an end-of-archive marker, a block of
    zeros. ``tar`` writes two; one is asked for, since every member before
    it is then whole. An archive that stops where a member ends, or part-way
    through a header, is refused: ``tarfile`` would read it as complete.
    """
    offset = 0
    long_names = 0
    while offset + tarfile.BLOCKSIZE <= len(raw):
        header = raw[offset : offset + tarfile.BLOCKSIZE]
        if not header.strip(b"\0"):
            return None, offset
        kind = header[156:157]
        if kind in (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE):
            return (
                "the archive has pax headers (only the GNU and ustar formats are read)"
            ), offset
        if kind == tarfile.GNUTYPE_SPARSE:
            return "a member is a sparse file", offset
        size = _header_size(header[124:136])
        if size is None:
            return "a member's size is negative or not a number", offset
        if kind in (tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK):
            long_names += 1
            if long_names > 2:
                return "a member has more than two long-name headers", offset
            if size > _MAX_LONG_NAME_BYTES:
                return f"a member name is over {_MAX_LONG_NAME_BYTES} bytes", offset
            has_data = True
        else:
            long_names = 0
            # An old-style entry whose name ends in a slash is a directory
            # to some readers and a file to others.
            if (
                size
                and kind == tarfile.AREGTYPE
                and header[:100].split(b"\0", 1)[0].endswith(b"/")
            ):
                return "an old-style directory entry has data", offset
            has_data = (
                kind in tarfile.REGULAR_TYPES or kind not in tarfile.SUPPORTED_TYPES
            )
        offset += tarfile.BLOCKSIZE
        if has_data:
            offset += -(-size // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE
    # Past the end, the last member is cut short and is reported as that.
    if 0 < offset <= len(raw):
        return "the archive has no end-of-archive marker", offset
    return None, offset


def _header_size(field: bytes) -> int | None:
    """A header's size field as ``tarfile`` reads it, or ``None`` when it cannot."""
    if field[0] in (0o200, 0o377):
        if field[0] == 0o377:
            return None
        return int.from_bytes(field[1:], "big")
    try:
        size = int(field.split(b"\0", 1)[0].decode("ascii").strip() or "0", 8)
    except ValueError:
        return None
    return size if size >= 0 else None


def _member_path(name: str) -> tuple[str, ...] | None:
    """Split a member name into components below the artifact's root.

    Leading ``./`` and trailing ``/`` are dropped, so a directory packed from
    inside itself gives ``()`` for its own entry. Returns ``None`` for a name
    that is absolute, empty in a component, or holds ``.``, ``..`` or a NUL.
    """
    if "\x00" in name or name.startswith("/"):
        return None
    parts = name.split("/")
    while parts and parts[-1] == "":
        parts.pop()
    leading = 0
    while leading < len(parts) and parts[leading] == ".":
        leading += 1
    parts = parts[leading:]
    if any(part in ("", ".", "..") for part in parts):
        return None
    return tuple(parts)


def _non_directory_ancestor(
    tree: dict[tuple[str, ...], str], path: tuple[str, ...], max_depth: int
) -> str | None:
    """The kind of the first ancestor of ``path`` that is not a directory.

    Only the first ``max_depth`` ancestors are looked at, so the work for
    one member does not grow with the length of its name. A member deeper
    than that is left out for its depth whatever is above it.
    """
    for depth in range(1, min(len(path), max_depth + 1)):
        kind = tree.get(path[:depth])
        if kind is not None and kind != "dir":
            return kind
    return None


def _encoded_len(text: str) -> int:
    return len(text.encode("utf-8", "surrogateescape"))


def _name_over_limits(
    path: tuple[str, ...], prefix_bytes: int, limits: TransferLimits
) -> str | None:
    """Why a member's name is too long to restore, or ``None`` when it is not."""
    if len(path) > limits.max_depth:
        return f"more than {limits.max_depth} levels deep"
    if any(_encoded_len(part) > limits.max_component_bytes for part in path):
        return f"a name over {limits.max_component_bytes} bytes"
    if prefix_bytes + _encoded_len("/".join(path)) + 1 > limits.max_path_bytes:
        return f"a path over {limits.max_path_bytes} bytes"
    return None


def _link_problem(target: str, depth: int, limits: TransferLimits) -> str | None:
    """Why a symbolic link is left out, or ``None`` when it is kept.

    A kept target is relative, is within the name limits, and steps up only
    before its first name and at most ``depth`` times, the number of levels
    the link's directory is below the artifact's top.
    """
    if not target or "\x00" in target or target.startswith("/"):
        return "link pointing outside the artifact"
    # Length first, so a very long target costs nothing more.
    if len(target) > limits.max_path_bytes:
        return "link target over the length limits"
    parts = target.split("/")
    ups = 0
    while ups < len(parts) and parts[ups] == "..":
        ups += 1
    if ups > depth:
        return "link pointing outside the artifact"
    if ".." in parts[ups:]:
        return "link target with '..' after a name"
    if _encoded_len(target) > limits.max_path_bytes or any(
        _encoded_len(part) > limits.max_component_bytes for part in parts
    ):
        return "link target over the length limits"
    return None


def _safe_mtime(mtime: object) -> int:
    """A member's modification time as a value any tar header can hold."""
    try:
        value = int(mtime)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError):
        return 0
    return min(max(value, 0), 0o77777777777)


def _only_changed_file_warnings(packing: Any) -> bool:
    """Whether ``tar`` exited 1 only because files changed while it read them.

    The agent's processes may still be writing or deleting. The archive is
    then rebuilt like any other. A line about a socket that was left out
    may stand beside those warnings; it is not what made ``tar`` exit 1.
    """
    lines = [line.strip().lower() for line in packing.stderr.splitlines()]
    lines = [line for line in lines if line and not line.endswith(_LEFT_OUT_WARNINGS)]
    return (
        packing.returncode == 1
        and bool(lines)
        and all(line.endswith(_CHANGED_FILE_WARNINGS) for line in lines)
    )


def _tail(text: str, chars: int = 500) -> str:
    return text.strip()[-chars:]


def _one_line(text: str, chars: int = 200) -> str:
    """The end of ``text`` as one printable line, for a score's explanation."""
    printable = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(printable.split())[-chars:]

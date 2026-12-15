"""Tests for moving artifacts from the agent's sandbox to a separate verifier."""

import gzip
import io
import itertools
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from helpers import NEEDS_POSIX_HOST, RootedSandbox
from inspect_ai.util import ExecResult, concurrency
from inspect_harbor._harbor import artifact_transfer
from inspect_harbor._harbor.artifact_transfer import (
    MAX_CONCURRENT_TRANSFERS,
    ArtifactResult,
    TransferLimits,
    VerifierEnvironmentError,
    VerifierUsers,
    describe_incomplete,
    planned_skips,
    rebuild_archive,
    transfer_artifacts,
    verifier_users,
)
from inspect_harbor._harbor.verifier_plan import (
    SKIP_CLAIM_CONFLICT,
    SKIP_OVERLAPS_TESTS,
    PlannedArtifact,
)

LIMITS = TransferLimits()
USERS = VerifierUsers(housekeeping="root", owner="1000:1000")


def _member(
    name: str,
    *,
    type: bytes = tarfile.REGTYPE,
    data: bytes = b"",
    linkname: str = "",
    mode: int = 0o644,
) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.type = type
    info.size = len(data)
    info.linkname = linkname
    info.mode = mode
    info.uid = info.gid = 1000
    return info, data


def _archive(*members: tuple[tarfile.TarInfo, bytes]) -> bytes:
    """A tar archive of a directory packed from inside itself."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(_member(".", type=tarfile.DIRTYPE, mode=0o755)[0])
        for info, data in members:
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def _names(archive: bytes) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        return {member.name: member for member in tar.getmembers()}


def _lying_header() -> bytes:
    """An archive whose last file is shorter than its header says."""
    whole = _archive(_member("./f", data=b"x" * 2000))
    return whole[: whole.index(b"x" * 2000) + 700]


def _bad_checksum() -> bytes:
    whole = bytearray(_archive(_member("./f", data=b"x")))
    whole[148:156] = b"0000000\0"
    return bytes(whole)


def _header(name: str, *, type: bytes, size: bytes) -> bytes:
    """One header block with the size field written as given."""
    info = tarfile.TarInfo(name)
    info.type = type
    block = bytearray(info.tobuf(tarfile.GNU_FORMAT))
    block[124:136] = size.ljust(12, b"\0")
    block[148:156] = b" " * 8
    block[148:156] = b"%06o\0 " % sum(block)
    return bytes(block)


def _sparse() -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(_member(".", type=tarfile.DIRTYPE)[0])
        info = _member("./sparse", type=tarfile.GNUTYPE_SPARSE)[0]
        tar.addfile(info)
    return out.getvalue()


@pytest.mark.parametrize(
    ("member", "reason"),
    [
        pytest.param(
            _member("./abs", type=tarfile.SYMTYPE, linkname="/etc/shadow"),
            "link pointing outside",
            id="absolute-symlink",
        ),
        pytest.param(
            _member("./up", type=tarfile.SYMTYPE, linkname="../secret"),
            "link pointing outside",
            id="symlink-above-the-top",
        ),
        pytest.param(
            _member("./sub/up", type=tarfile.SYMTYPE, linkname="../../secret"),
            "link pointing outside",
            id="deeper-symlink-above-the-top",
        ),
        pytest.param(
            _member("./sub/back", type=tarfile.SYMTYPE, linkname="other/../kept.txt"),
            "'..' after a name",
            id="symlink-stepping-up-after-a-name",
        ),
        pytest.param(
            _member("./long-link", type=tarfile.SYMTYPE, linkname="a" * 256),
            "link target over",
            id="long-link-target",
        ),
        pytest.param(
            _member("./hard", type=tarfile.LNKTYPE, linkname="./elsewhere"),
            "hard link to something not transferred",
            id="hard-link-to-nothing",
        ),
        pytest.param(_member("./fifo", type=tarfile.FIFOTYPE), "not a file", id="fifo"),
        pytest.param(_member("./dev", type=tarfile.CHRTYPE), "not a file", id="device"),
        pytest.param(
            _member("./" + "n" * 256, data=b"x"), "name over 255", id="long-name"
        ),
        pytest.param(
            _member("./" + "/".join(["d"] * 101), data=b"x"),
            "levels deep",
            id="too-deep",
        ),
        pytest.param(
            _member("./" + "/".join(["p" * 200] * 20), data=b"x"),
            "path over 4000",
            id="long-path",
        ),
    ],
)
def test_unsafe_member_is_left_out_and_counted(
    member: tuple[tarfile.TarInfo, bytes], reason: str
) -> None:
    """A member the verifier should not get is dropped; the rest arrives."""
    raw = _archive(_member("./kept.txt", data=b"kept"), member)

    archive, result = rebuild_archive(raw, root="/app/out", limits=LIMITS)

    assert archive is not None
    assert result.status == "ok"
    assert result.skipped_members == 1
    assert reason in result.skipped_examples[0]
    assert sum(result.skipped_reasons.values()) == 1
    # The verifier gets the artifact with a hole in it, and the score says so.
    assert result.incomplete
    assert "1 of 1 artifact entries reached the verifier with members left out" in (
        describe_incomplete([result]) or ""
    )
    assert list(_names(archive)) == ["app/out/kept.txt"]


def test_link_that_steps_up_inside_the_artifact_is_kept() -> None:
    """A link to a sibling directory, as package managers make, arrives."""
    raw = _archive(
        _member("./node_modules/tool/run", data=b"#!/bin/sh\n", mode=0o755),
        _member(
            "./node_modules/.bin/run", type=tarfile.SYMTYPE, linkname="../tool/run"
        ),
        _member("./lib/deep/top", type=tarfile.SYMTYPE, linkname="../.."),
    )

    archive, result = rebuild_archive(raw, root="/app/out", limits=LIMITS)

    assert archive is not None
    assert (result.status, result.skipped_members) == ("ok", 0)
    names = _names(archive)
    assert names["app/out/node_modules/.bin/run"].linkname == "../tool/run"
    assert names["app/out/lib/deep/top"].linkname == "../.."


@NEEDS_POSIX_HOST
def test_no_pair_of_kept_links_leads_out_of_the_artifact(tmp_path: Path) -> None:
    """Every pair of short link targets is resolved by the operating system.

    Two links are placed at each pair of levels with each pair of targets of
    up to three steps that the filter keeps, and both must resolve inside.
    """
    steps = ("..", "a", "l", "m")
    targets = [
        "/".join(parts)
        for length in (1, 2, 3)
        for parts in itertools.product(steps, repeat=length)
    ]
    places = ("", "a/", "a/a/")

    def kept(place: str, target: str) -> bool:
        raw = _archive(
            _member("./a", type=tarfile.DIRTYPE, mode=0o755),
            _member("./a/a", type=tarfile.DIRTYPE, mode=0o755),
            _member(f"./{place}l", type=tarfile.SYMTYPE, linkname=target),
        )
        archive, _ = rebuild_archive(raw, root="/app/out", limits=LIMITS)
        assert archive is not None
        return f"app/out/{place}l" in _names(archive)

    keepable = [
        (place, target) for place in places for target in targets if kept(place, target)
    ]
    assert ("a/a/", "../..") in keepable
    assert ("", "a/m") in keepable

    top = Path(os.path.realpath(tmp_path)) / "out"
    (top / "a" / "a").mkdir(parents=True)
    for (place_l, target_l), (place_m, target_m) in itertools.product(
        keepable, repeat=2
    ):
        links = {top / place_l / "l": target_l, top / place_m / "m": target_m}
        for link, target in links.items():
            os.symlink(target, link)
        try:
            for link in links:
                resolved = os.path.realpath(link)
                assert resolved == str(top) or resolved.startswith(f"{top}/"), (
                    f"{links} resolves to {resolved}"
                )
        finally:
            for link in links:
                link.unlink()


def test_second_name_of_a_kept_file_is_restored_as_a_file() -> None:
    """A hard link to a file of the artifact arrives as that file's content."""
    raw = _archive(
        _member("./deps", type=tarfile.DIRTYPE, mode=0o755),
        _member("./deps/tool-1a2b", data=b"binary", mode=0o755),
        _member("./tool", type=tarfile.LNKTYPE, linkname="./deps/tool-1a2b"),
        # Not second names of a kept file: a directory, and a later member.
        _member("./dir-link", type=tarfile.LNKTYPE, linkname="./deps"),
        _member("./early", type=tarfile.LNKTYPE, linkname="./late"),
        _member("./late", data=b"x"),
    )

    archive, result = rebuild_archive(raw, root="/app/out", limits=LIMITS)

    assert archive is not None
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        members = {m.name: m for m in tar.getmembers()}
        tool = members["app/out/tool"]
        assert tool.isreg() and tool.mode == 0o755
        extracted = tar.extractfile(tool)
        assert extracted is not None and extracted.read() == b"binary"
    assert "app/out/dir-link" not in members and "app/out/early" not in members
    assert (result.files, result.bytes) == (3, 13)
    assert result.skipped_reasons == {"hard link to something not transferred": 2}

    whole = _archive(
        _member("./a", data=b"same"), _member("./b", type=tarfile.LNKTYPE, linkname="a")
    )
    _, complete = rebuild_archive(whole, root="/app/out", limits=LIMITS)
    assert (complete.files, complete.skipped_members) == (2, 0)
    assert not complete.incomplete


def test_second_names_count_toward_the_size_limit() -> None:
    """Each name of a file is charged its size, as it costs in the verifier."""
    raw = _archive(
        _member("./big", data=b"x" * 40_000),
        _member("./again", type=tarfile.LNKTYPE, linkname="./big"),
    )

    archive, result = rebuild_archive(
        raw, root="/app/out", limits=TransferLimits(max_bytes=65536)
    )

    assert archive is None
    assert (result.status, result.reason) == (
        "too_large",
        "file sizes add up to over 65536 bytes",
    )


def test_members_below_a_left_out_directory_go_with_it() -> None:
    """Leaving out a directory leaves out what is below it, without refusing."""
    long_dir = "./" + "n" * 256
    raw = _archive(
        _member(long_dir, type=tarfile.DIRTYPE),
        _member(f"{long_dir}/inside.txt", data=b"x"),
        _member("./kept.txt", data=b"kept"),
    )

    archive, result = rebuild_archive(raw, root="/app/out", limits=LIMITS)

    assert archive is not None
    assert result.skipped_members == 2
    assert list(_names(archive)) == ["app/out/kept.txt"]


def test_a_very_deep_name_costs_no_more_than_its_length() -> None:
    """A member is left out for its depth without a walk over every ancestor."""
    raw = _archive(
        _member("./" + "a/" * 30_000 + "f", data=b"x"),
        _member("./" * 30_000 + "kept.txt", data=b"kept"),
    )

    started = time.monotonic()
    archive, result = rebuild_archive(raw, root="/app/out", limits=LIMITS)

    assert time.monotonic() - started < 3
    assert archive is not None
    assert result.skipped_reasons == {"more than 100 levels deep": 1}
    assert list(_names(archive)) == ["app/out/kept.txt"]


def test_archive_that_takes_too_long_to_read_is_refused() -> None:
    """The clock is checked before each member, so reading can be given up."""
    raw = _archive(_member("./a.txt", data=b"x"))

    archive, result = rebuild_archive(
        raw, root="/app/out", limits=LIMITS, give_up_at=time.monotonic() - 1
    )

    assert archive is None
    assert (result.status, result.reason) == (
        "refused",
        "the archive took too long to read",
    )


def test_chain_of_long_name_headers_is_not_read() -> None:
    """A run of long-name headers, which the reader follows by recursion, is refused."""
    name = tarfile.TarInfo("././@LongLink")
    name.type = tarfile.GNUTYPE_LONGNAME
    name.size = 512
    raw = b"".join(name.tobuf(tarfile.GNU_FORMAT) + b"a" * 512 for _ in range(2000))

    archive, result = rebuild_archive(raw, root="/app/out", limits=LIMITS)

    assert archive is None
    assert result.status == "refused"
    assert result.reason == "a member has more than two long-name headers"


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        pytest.param(
            # A directory is stepped over without its size, so a size that
            # another reader takes as an offset must not get that far.
            _header("./d", type=tarfile.DIRTYPE, size=b"\xff" * 12)
            + _header("./x", type=tarfile.XHDTYPE, size=b"00000000000"),
            "a member's size is negative or not a number",
            id="negative-binary-size",
        ),
        pytest.param(
            _header("./f", type=tarfile.REGTYPE, size=b"-0000001000"),
            "a member's size is negative or not a number",
            id="negative-octal-size",
        ),
        pytest.param(
            _header("./f", type=tarfile.REGTYPE, size=b"-0000001000") + b"\0",
            "a member's size is negative or not a number",
            id="negative-octal-size-and-a-part-block",
        ),
        pytest.param(
            _header("././@LongLink", type=tarfile.GNUTYPE_LONGNAME, size=b"00000001000")
            + b"long".ljust(512, b"\0")
            + _header("x/", type=tarfile.AREGTYPE, size=b"00000001000")
            + _header("./x", type=tarfile.XHDTYPE, size=b"00000000000"),
            "an old-style directory entry has data",
            id="old-style-directory-with-data",
        ),
        pytest.param(
            _header("././@LongLink", type=tarfile.GNUTYPE_LONGNAME, size=b"00000200001")
            + b"a" * 65537,
            "a member name is over 65536 bytes",
            id="name-over-the-cap",
        ),
    ],
)
def test_header_whose_extent_is_not_certain_is_not_read(
    raw: bytes, reason: str
) -> None:
    """Nothing is stepped over as data that another reader would take as a header."""
    started = time.monotonic()
    archive, result = rebuild_archive(raw, root="/app/out", limits=LIMITS)

    assert time.monotonic() - started < 3
    assert archive is None
    assert (result.status, result.reason) == ("refused", reason)


def test_archive_with_pax_headers_is_not_read() -> None:
    """Reading pax headers can cost far more than the archive's size."""
    out = io.BytesIO()
    with tarfile.open(
        fileobj=out,
        mode="w",
        format=tarfile.PAX_FORMAT,
        pax_headers={f"k{i}": "v" for i in range(1000)},
    ) as tar:
        tar.addfile(_member(".", type=tarfile.DIRTYPE, mode=0o755)[0])
        info, data = _member("./a.txt", data=b"x")
        tar.addfile(info, io.BytesIO(data))

    archive, result = rebuild_archive(out.getvalue(), root="/app/out", limits=LIMITS)

    assert archive is None
    assert (result.status, result.reason) == (
        "refused",
        "the archive has pax headers (only the GNU and ustar formats are read)",
    )


def test_kept_members_are_normalised() -> None:
    """Descending links, names at the limit and file modes survive; owners do not."""
    name = "n" * 255
    raw = _archive(
        _member("./sub/deep/file.txt", data=b"deep"),
        _member("./link", type=tarfile.SYMTYPE, linkname="sub/deep/file.txt"),
        _member(f"./{name}", data=b"x"),
        _member("./tool", data=b"#!/bin/sh\n", mode=0o6777),
    )

    archive, result = rebuild_archive(raw, root="/app/out", limits=LIMITS)

    assert archive is not None
    members = _names(archive)
    assert list(members) == [
        "app/out/sub",
        "app/out/sub/deep",
        "app/out/sub/deep/file.txt",
        "app/out/link",
        f"app/out/{name}",
        "app/out/tool",
    ]
    assert members["app/out/link"].linkname == "sub/deep/file.txt"
    assert members["app/out/tool"].mode == 0o755
    assert {(m.uid, m.gid) for m in members.values()} == {(0, 0)}
    assert (result.files, result.bytes, result.skipped_members) == (3, 15, 0)
    assert not result.incomplete and describe_incomplete([result]) is None
    assert result.sha256 is not None and len(result.sha256) == 64


@pytest.mark.parametrize(
    ("raw", "status", "reason"),
    [
        pytest.param(
            _archive(_member("./a", data=b"1"), _member("./a", data=b"2")),
            "refused",
            "repeated",
            id="duplicate-name",
        ),
        pytest.param(
            _archive(_member("./a", data=b"1"), _member("./a", type=tarfile.DIRTYPE)),
            "refused",
            "repeated",
            id="duplicate-name-other-type",
        ),
        pytest.param(
            _archive(_member("/etc/passwd", data=b"x")),
            "refused",
            "absolute or has an empty, '.' or '..' component",
            id="absolute-name",
        ),
        pytest.param(
            _archive(_member("./../escape", data=b"x")),
            "refused",
            "absolute or has an empty, '.' or '..' component",
            id="dotdot-name",
        ),
        pytest.param(
            _archive(_member("./a/./b", data=b"x")),
            "refused",
            "absolute or has an empty, '.' or '..' component",
            id="dot-inside-name",
        ),
        pytest.param(
            _archive(_member("./f", data=b"x"), _member("./f/child", data=b"x")),
            "refused",
            "below a file",
            id="below-a-file",
        ),
        pytest.param(
            _archive(
                _member("./l", type=tarfile.SYMTYPE, linkname="sub"),
                _member("./l/child", data=b"x"),
            ),
            "refused",
            "below a symbolic link",
            id="below-a-link",
        ),
        pytest.param(
            _archive(
                _member("./l", type=tarfile.SYMTYPE, linkname="/etc"),
                _member("./l/passwd", data=b"x"),
            ),
            "refused",
            "below a member that was left out",
            id="below-a-left-out-link",
        ),
        pytest.param(
            _lying_header(), "refused", "shorter than its header", id="lying-header"
        ),
        pytest.param(_sparse(), "refused", "sparse", id="sparse"),
        pytest.param(
            b"not a tar archive" * 100, "refused", "not a number", id="garbage"
        ),
        pytest.param(_bad_checksum(), "refused", "readable", id="bad-checksum"),
        pytest.param(
            gzip.compress(_archive(_member("./a", data=b"1"))),
            "refused",
            "readable",
            id="compressed",
        ),
        pytest.param(b"", "refused", "readable", id="empty"),
        pytest.param(
            # Every member is whole; the zero blocks that end an archive are gone.
            _archive(_member("./a", data=b"1"))[:1536],
            "refused",
            "end-of-archive marker",
            id="no-end-of-archive-marker",
        ),
        pytest.param(
            _archive(*[_member(f"./f{i}") for i in range(30)]),
            "too_large",
            "more than 20 members",
            id="too-many-members",
        ),
        pytest.param(
            _archive(_member("./a/b/c/d/e/f/g/h/i/j/k/l/m/n/o/p/q/r/s/t/u", data=b"")),
            "too_large",
            "more than 20 members",
            id="too-many-implied-directories",
        ),
        pytest.param(
            _archive(_member("./big", data=b"x" * 70_000)),
            "too_large",
            "over 65536 bytes",
            id="over-the-size-cap",
        ),
    ],
)
def test_bad_archive_is_refused_whole(raw: bytes, status: str, reason: str) -> None:
    """An archive that contradicts itself or is over a cap yields nothing."""
    limits = TransferLimits(max_bytes=65536, max_members=20)

    archive, result = rebuild_archive(raw, root="/app/out", limits=limits)

    assert archive is None
    assert result.status == status
    assert reason in (result.reason or "")
    assert (result.files, result.bytes, result.sha256) == (0, 0, None)


def _unpadded(raw: bytes, size: int) -> bytes:
    """An archive cut short, as a crafted one may be."""
    return raw[:size]


@pytest.mark.parametrize(
    ("raw", "status", "reason"),
    [
        pytest.param(
            _archive(_member("./a", data=b"1")) + b"\0" * 70_000,
            "too_large",
            "archive is over 65536 bytes",
            id="archive-as-read",
        ),
        pytest.param(
            # The header claims more than the cap; the data is never read.
            _unpadded(_archive(_member("./big", data=b"x" * 70_000)), 2048),
            "too_large",
            "file sizes add up to over 65536 bytes",
            id="declared-file-sizes",
        ),
        pytest.param(
            # 63 488 bytes as read, 71 680 once rebuilt with its padding.
            _unpadded(_archive(_member("./big", data=b"x" * 61_500)), 63_488),
            "too_large",
            "rebuilt archive is over 65536 bytes",
            id="rebuilt-archive",
        ),
    ],
)
def test_each_size_check_refuses_on_its_own(
    raw: bytes, status: str, reason: str
) -> None:
    """The cap holds for the archive as read, its file sizes and what is sent."""
    limits = TransferLimits(max_bytes=65536)

    archive, result = rebuild_archive(raw, root="/app/out", limits=limits)

    assert archive is None
    assert (result.status, result.reason) == (status, reason)


def test_artifact_that_is_itself_a_link_is_refused_by_name() -> None:
    """The link is not followed, and the reason says what was found."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as tar:
        tar.addfile(_member("out", type=tarfile.SYMTYPE, linkname="out-v2")[0])

    archive, result = rebuild_archive(out.getvalue(), root="/app/out", limits=LIMITS)

    assert archive is None
    assert result.status == "refused"
    assert result.reason == "the artifact's path is a symbolic link"


def test_file_artifact_must_be_the_only_member() -> None:
    """A file artifact's archive holds that file and nothing else."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for info, data in (
            _member("answer.txt", data=b"42"),
            _member("extra", data=b"x"),
        ):
            tar.addfile(info, io.BytesIO(data))
    one = out.getvalue()

    archive, result = rebuild_archive(one, root="/app/answer.txt", limits=LIMITS)
    assert archive is None and "second member" in (result.reason or "")

    archive, result = rebuild_archive(one, root="/app/other.txt", limits=LIMITS)
    assert archive is None and "does not start with" in (result.reason or "")


@pytest.mark.parametrize(
    ("later", "redundant"),
    [
        pytest.param(
            PlannedArtifact(
                source="/logs/artifacts/model.patch", skip_reason=SKIP_CLAIM_CONFLICT
            ),
            True,
            id="inside-the-implicit-collection",
        ),
        pytest.param(
            PlannedArtifact(
                source="/app/b", destination="out", skip_reason=SKIP_CLAIM_CONFLICT
            ),
            False,
            id="another-source",
        ),
        pytest.param(
            PlannedArtifact(source="/work/sub/file", skip_reason=SKIP_CLAIM_CONFLICT),
            False,
            id="inside-an-entry-with-excludes",
        ),
        pytest.param(
            PlannedArtifact(source="/tests/x", skip_reason=SKIP_OVERLAPS_TESTS),
            False,
            id="overlaps-tests",
        ),
    ],
)
def test_only_a_skip_covered_by_an_earlier_entry_is_redundant(
    later: PlannedArtifact, redundant: bool
) -> None:
    """A skipped entry is redundant only when an earlier entry delivers its files."""
    plan = [
        PlannedArtifact(source="/logs/artifacts"),
        PlannedArtifact(source="/app/a", destination="out"),
        PlannedArtifact(source="/work", exclude=["sub"]),
        later,
    ]

    decided = planned_skips(plan)

    assert [reason for _, reason, _ in decided[:3]] == [None, None, None]
    assert decided[3][1:] == (later.skip_reason, redundant)
    result = ArtifactResult(
        source=later.source, status="skipped", reason="r", redundant=redundant
    )
    assert (describe_incomplete([result]) is None) is redundant


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("shell", ["sh", "bash", "dash", "busybox sh"])
@pytest.mark.parametrize(
    "script",
    [artifact_transfer._EMPTY_DIR_SCRIPT, artifact_transfer._PREPARE_DIR_SCRIPT],
    ids=["empty", "prepare"],
)
def test_directory_is_emptied_with_the_shell_alone(
    tmp_path: Path, shell: str, script: str
) -> None:
    """Every kind of name goes, the directory stays, and no other tool is run."""
    if shutil.which(shell.split()[0]) is None:
        pytest.skip(f"{shell} is not installed")
    tools = tmp_path / "bin"
    tools.mkdir()
    for tool in ("rm", "mkdir", "chmod", "ls"):
        (tools / tool).symlink_to(shutil.which(tool) or tool)
    target = tmp_path / "logs"
    (target / "sub" / ".deep").mkdir(parents=True)
    for name in (
        "reward.txt",
        ".hidden",
        "..two-dots",
        "-rf",
        "a b",
        "*",
        "...",
        ".x.",
    ):
        (target / name).write_text("old", encoding="utf-8")
    (target / "link").symlink_to(tmp_path / "outside")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "kept").write_text("kept", encoding="utf-8")
    target.chmod(0o750)

    def run(path: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [shutil.which(shell.split()[0]) or shell, *shell.split()[1:]]
            + ["-c", script, "sh", str(path)],
            env={"PATH": str(tools)},
            capture_output=True,
            text=True,
            check=False,
        )

    done = run(target)

    assert (done.returncode, done.stderr) == (0, "")
    assert list(target.iterdir()) == []
    assert stat.S_IMODE(target.stat().st_mode) == 0o750
    assert (tmp_path / "outside" / "kept").exists()
    # An empty directory is emptied again without complaint.
    assert run(target).returncode == 0


@NEEDS_POSIX_HOST
def test_emptying_does_not_follow_a_link_or_accept_a_missing_directory(
    tmp_path: Path,
) -> None:
    """What a link points to is left alone, and a missing directory is an error."""
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "kept").write_text("kept", encoding="utf-8")
    (tmp_path / "link").symlink_to(tmp_path / "real")

    def run(path: Path) -> int:
        return subprocess.run(
            ["sh", "-c", artifact_transfer._EMPTY_DIR_SCRIPT, "sh", str(path)],
            capture_output=True,
            check=False,
        ).returncode

    assert run(tmp_path / "link") == 0
    assert (tmp_path / "real" / "kept").exists()
    assert run(tmp_path / "real" / "kept") == 0
    assert run(tmp_path / "missing") == 1
    # A directory that cannot be listed is not reported as emptied.
    (tmp_path / "real").chmod(0o300)
    try:
        assert run(tmp_path / "real") == (0 if os.geteuid() == 0 else 1)
    finally:
        (tmp_path / "real").chmod(0o700)


def _sandboxes(tmp_path: Path) -> tuple[RootedSandbox, RootedSandbox]:
    return RootedSandbox(tmp_path / "agent"), RootedSandbox(tmp_path / "verifier")


@NEEDS_POSIX_HOST
async def test_artifacts_are_restored_at_their_source_paths(tmp_path: Path) -> None:
    """A real tree goes through real ``tar`` on both sides."""
    agent, verifier = _sandboxes(tmp_path)
    out = agent.path("/app/out")
    (out / "sub").mkdir(parents=True)
    (out / "sub" / "result.txt").write_text("42", encoding="utf-8")
    (out / "node_modules").mkdir()
    (out / "node_modules" / "big.bin").write_bytes(b"x" * 1000)
    (out / ("n" * 255)).write_text("name at the limit", encoding="utf-8")
    os.symlink("sub/result.txt", out / "good-link")
    os.symlink("/etc/passwd", out / "bad-link")
    agent.path("/work").mkdir()
    agent.path("/work/answer.txt").write_text("7", encoding="utf-8")
    # What the verifier's image already holds at the targets is replaced.
    verifier.path("/app/out").mkdir(parents=True)
    verifier.path("/app/out/stale.txt").write_text("stale", encoding="utf-8")
    verifier.path("/work/answer.txt").mkdir(parents=True)

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/app/out", exclude=["node_modules"]),
            PlannedArtifact(source="/work/answer.txt"),
            PlannedArtifact(source="/nowhere"),
        ],
        LIMITS,
        USERS,
    )

    restored = verifier.path("/app/out")
    assert sorted(p.name for p in restored.iterdir()) == sorted(
        ["sub", "good-link", "n" * 255]
    )
    assert (restored / "good-link").read_text(encoding="utf-8") == "42"
    assert os.readlink(restored / "good-link") == "sub/result.txt"
    assert verifier.path("/work/answer.txt").read_text(encoding="utf-8") == "7"
    assert [(r.status, r.kind, r.files, r.skipped_members) for r in results] == [
        ("ok", "directory", 2, 1),
        ("ok", "file", 1, 0),
        ("missing", None, 0, 0),
    ]
    assert all(r.sha256 for r in results[:2])
    assert describe_incomplete(results) is not None
    # Extracted as the housekeeping user, then handed to the grader's user.
    assert ("/logs/verifier/.inspect-harbor-artifact-staged.tar", "root") in (
        verifier.writes
    )
    assert any(line.startswith("-R -h 1000:1000 ") for line in verifier.chowns)
    # Nothing is left behind in either sandbox.
    assert not list(agent.path("/tmp").glob(".inspect-harbor-*"))
    assert not list(verifier.path("/logs/verifier").iterdir())


@NEEDS_POSIX_HOST
async def test_artifact_blocked_by_an_earlier_one_is_reported_not_raised(
    tmp_path: Path,
) -> None:
    """An entry inside an earlier one cannot be stopped from grading by its content.

    The first entry restores a link that points nowhere at the place the
    second entry's file belongs in.
    """
    agent, verifier = _sandboxes(tmp_path)
    work = agent.path("/app/work")
    (work / "elsewhere").mkdir(parents=True)
    (work / "elsewhere" / "answer.txt").write_text("41", encoding="utf-8")
    os.symlink("elsewhere", work / "sub")

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/app/work", exclude=["elsewhere"]),
            PlannedArtifact(source="/app/work/sub/answer.txt"),
        ],
        LIMITS,
        USERS,
    )

    assert os.path.islink(verifier.path("/app/work/sub"))
    assert [(r.status, r.transferred) for r in results] == [
        ("ok", True),
        ("failed", False),
    ]
    assert (
        results[1].reason
        == "its place in the verifier is taken by content of /app/work"
    )
    assert describe_incomplete(results) is not None


@NEEDS_POSIX_HOST
async def test_artifact_below_an_earlier_file_artifact_is_reported_not_raised(
    tmp_path: Path,
) -> None:
    """The earlier entry may be a file when it is read and a directory later."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/data").mkdir(parents=True)
    agent.path("/data/a").write_text("a file for now", encoding="utf-8")

    def swap(cmd: list[str]) -> ExecResult[str] | None:
        # Once the first entry is restored, the agent's side changes shape.
        if verifier.path("/data/a").is_file() and agent.path("/data/a").is_file():
            agent.path("/data/a").unlink()
            agent.path("/data/a").mkdir()
            (agent.path("/data/a") / "b").write_text("inside", encoding="utf-8")
        return None

    agent.on_exec = swap

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/data/a", destination="x"),
            PlannedArtifact(source="/data/a/b", destination="y"),
        ],
        LIMITS,
        USERS,
    )

    assert [(r.status, r.kind) for r in results] == [("ok", "file"), ("failed", "file")]
    assert verifier.path("/data/a").read_text(encoding="utf-8") == "a file for now"


@NEEDS_POSIX_HOST
async def test_only_directories_made_for_an_artifact_are_opened_up(
    tmp_path: Path,
) -> None:
    """A directory created for an artifact is writable by any grading user."""
    agent, verifier = _sandboxes(tmp_path)
    for name in ("made", "kept"):
        agent.path(f"/{name}/dir").mkdir(parents=True)
        agent.path(f"/{name}/dir/f").write_text("x", encoding="utf-8")
        agent.path(f"/{name}-file").mkdir()
        agent.path(f"/{name}-file/answer.txt").write_text("42", encoding="utf-8")
    # What the verifier's image already has is not made world-writable.
    verifier.path("/kept/dir").mkdir(parents=True)
    verifier.path("/kept/dir").chmod(0o750)
    verifier.path("/kept-file").mkdir()
    verifier.path("/kept-file").chmod(0o750)

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/made/dir"),
            PlannedArtifact(source="/made-file/answer.txt"),
            PlannedArtifact(source="/kept/dir"),
            PlannedArtifact(source="/kept-file/answer.txt"),
        ],
        LIMITS,
        USERS,
    )

    assert [r.status for r in results] == ["ok"] * 4

    def mode(path: str) -> int:
        return stat.S_IMODE(verifier.path(path).stat().st_mode)

    assert (mode("/made/dir"), mode("/made-file")) == (0o777, 0o777)
    # The restored tree is made readable, not writable, by everyone.
    assert (mode("/kept/dir"), mode("/kept-file")) == (0o755, 0o750)
    assert verifier.path("/kept-file/answer.txt").read_text(encoding="utf-8") == "42"


@NEEDS_POSIX_HOST
async def test_one_artifact_is_finished_before_the_next_is_read(
    tmp_path: Path,
) -> None:
    """Artifacts move one at a time, so only one is ever in host memory."""
    agent, verifier = _sandboxes(tmp_path)
    order: list[str] = []
    for name in ("a", "b"):
        agent.path(f"/{name}").mkdir()
        agent.path(f"/{name}/f").write_text(name, encoding="utf-8")

    def note(side: str) -> Callable[[list[str]], None]:
        def on_exec(cmd: list[str]) -> None:
            if "tar -cf" in cmd[2]:
                order.append(f"pack {cmd[4]}")
            elif "tar -x" in cmd[2]:
                order.append(f"extract {cmd[6]}")

        return on_exec

    agent.on_exec = note("agent")
    verifier.on_exec = note("verifier")

    await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source="/a"), PlannedArtifact(source="/b")],
        LIMITS,
        USERS,
    )

    assert order == ["pack /a", "extract /a", "pack /b", "extract /b"]


def _failing_tar(cmd: list[str]) -> ExecResult[str] | None:
    if "tar -cf" in cmd[2]:
        return ExecResult(False, 2, "", "tar: boom")
    return None


def _raising(cmd: list[str]) -> Exception | None:
    return ConnectionError("sandbox is gone") if "tar -cf" in cmd[2] else None


def _garbage(agent: RootedSandbox) -> Callable[[list[str]], ExecResult[str] | None]:
    def on_exec(cmd: list[str]) -> ExecResult[str] | None:
        if "tar -cf" in cmd[2]:
            agent.path(cmd[7]).parent.mkdir(parents=True, exist_ok=True)
            agent.path(cmd[7]).write_bytes(b"\x00garbage" * 200)
            return ExecResult(True, 0, "", "")
        return None

    return on_exec


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("break_agent", "max_bytes", "status"),
    [
        pytest.param(lambda agent: _failing_tar, 10**6, "failed", id="tar-fails"),
        pytest.param(lambda agent: _raising, 10**6, "failed", id="exec-raises"),
        pytest.param(_garbage, 10**6, "refused", id="not-an-archive"),
        pytest.param(lambda agent: lambda cmd: None, 2000, "too_large", id="over-cap"),
    ],
)
async def test_agent_side_failure_skips_the_artifact_and_grading_goes_on(
    tmp_path: Path,
    break_agent: Callable[[RootedSandbox], Callable[[list[str]], object]],
    max_bytes: int,
    status: str,
) -> None:
    """Nothing the agent's sandbox does raises; the artifact is marked instead."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    # Larger than a pipe buffer, so that packing is cut off mid-write.
    agent.path("/app/big").write_bytes(b"x" * 2_000_000)
    agent.on_exec = break_agent(agent)  # type: ignore[assignment]

    [result] = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source="/app")],
        TransferLimits(max_bytes=max_bytes),
        USERS,
    )

    assert result.status == status
    assert result.incomplete
    # The verifier was not touched for an artifact that was not accepted.
    assert verifier.calls == [] and verifier.writes == []
    assert not verifier.path("/app").exists()


# ``head`` under a file size limit that ignores the signal for it, so that
# its write fails as it does when the disk is full.
_HEAD_THAT_RUNS_OUT_OF_SPACE = """\
#!{python}
import os, resource, signal, sys
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, ({limit}, {limit}))
os.execv({head!r}, ["head", *sys.argv[1:]])
"""


@NEEDS_POSIX_HOST
async def test_archive_that_could_not_be_written_whole_is_not_transferred(
    tmp_path: Path,
) -> None:
    """``tar`` succeeding is not enough: the packed file must hold all of it."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    agent.path("/app/a.txt").write_text("a", encoding="utf-8")
    agent.path("/app/b.txt").write_text("b", encoding="utf-8")
    # Room for the directory's header and one file's header and data, so the
    # packed file ends where a member ends.
    agent.shim(
        "head",
        _HEAD_THAT_RUNS_OUT_OF_SPACE.format(
            python=sys.executable, limit=3 * 512, head=shutil.which("head")
        ),
    )

    [result] = await transfer_artifacts(
        agent, verifier, [PlannedArtifact(source="/app")], LIMITS, USERS
    )

    assert (result.status, result.files, result.incomplete) == ("failed", 0, True)
    assert "could not be written" in (result.reason or "")
    assert not verifier.path("/app").exists()
    assert list(agent.path("/tmp").glob(".inspect-harbor-artifact-*")) == []


@NEEDS_POSIX_HOST
@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="root reads every file"
)
@pytest.mark.parametrize(
    "root", ["reads-it", "reads-it-no-file-user", "refused-too", "unavailable"]
)
async def test_file_the_default_user_cannot_read_is_packed_as_root(
    tmp_path: Path, root: str
) -> None:
    """Root is tried after a permission failure; without it the artifact fails."""
    agent, verifier = _sandboxes(tmp_path)
    agent.file_users = root != "reads-it-no-file-user"
    agent.path("/app").mkdir()
    agent.path("/app/ok.txt").write_text("fine", encoding="utf-8")
    secret = agent.path("/app/secret.txt")
    secret.write_text("root only", encoding="utf-8")
    secret.chmod(0)
    packs: list[list[str]] = []
    packed_modes: list[int] = []

    def on_exec(cmd: list[str]) -> None:
        if "tar -cf" in cmd[2]:
            packs.append(cmd)
            if root.startswith("reads-it") and len(packs) == 2:
                # The fake runs every command as one user; stand in for root.
                secret.chmod(0o600)
        elif cmd[2].startswith("rm -f") and agent.path(cmd[4]).exists():
            packed_modes.append(stat.S_IMODE(agent.path(cmd[4]).stat().st_mode))

    agent.on_exec = on_exec
    if root == "unavailable":
        agent.root_error = RuntimeError("no sudo or su in the image")

    [result] = await transfer_artifacts(
        agent, verifier, [PlannedArtifact(source="/app")], LIMITS, USERS
    )

    pack_users = [user for cmd, user in agent.calls if "tar -cf" in cmd[2]]
    assert pack_users == [None, "root"]
    # A packed archive is for the user that packed it and nobody else.
    assert packed_modes and all(mode & 0o077 == 0 for mode in packed_modes)
    handed_over = [
        cmd[-2:] for cmd, user in agent.calls if user == "root" and "chown" in cmd[2]
    ]
    if root == "reads-it":
        # Read back as the user that packed it.
        assert [user for _, user in agent.reads] == [None, "root"]
        assert handed_over == []
    elif root == "reads-it-no-file-user":
        # The file API reads as the default user only, so root's archive is
        # given to that user, and to no other.
        assert [user for _, user in agent.reads] == [None, None]
        assert handed_over == [[str(os.geteuid()), agent.reads[1][0]]]
    if root.startswith("reads-it"):
        assert (result.status, result.files, result.incomplete) == ("ok", 2, False)
        assert (
            verifier.path("/app/secret.txt").read_text(encoding="utf-8") == "root only"
        )
    else:
        # The agent's files are the agent's doing: graded without the artifact.
        assert (result.status, result.incomplete) == ("failed", True)
        assert not verifier.path("/app").exists()
        # One printable line for the explanation; the raw text in metadata.
        assert result.reason is not None and result.detail is not None
        assert "Permission denied" in result.reason
        assert "\n" in result.detail and "\n" not in result.reason
        assert "\n" not in (describe_incomplete([result]) or "")
        assert result.to_metadata()["detail"] == result.detail
    # Nothing packed is left behind, whoever wrote it.
    assert list(agent.path("/tmp").glob(".inspect-harbor-artifact-*")) == []
    removers = [user for cmd, user in agent.calls if cmd[2].startswith("rm -f")]
    assert removers == [None, "root"]
    # As root nothing is found through a path the image or the agent chose.
    for (cmd, user), (_, _, env) in zip(agent.calls, agent.exec_io, strict=True):
        if user == "root":
            assert cmd[0] == "/bin/sh"
            assert env["PATH"] == "/usr/sbin:/usr/bin:/sbin:/bin"
            assert env["LD_PRELOAD"] == env["LD_LIBRARY_PATH"] == ""
        else:
            assert cmd[0] != "/bin/sh" and "PATH" not in env


@pytest.mark.parametrize(
    ("returncode", "stderr", "failed"),
    [
        (1, "tar: ./a: file changed as we read it\n", False),
        (
            1,
            "tar: ./cache/t.tmp: File removed before we read it\n"
            "tar: ./cache: file changed as we read it\n",
            False,
        ),
        (
            1,
            "tar: ./c12.tmp: No such file or directory\n"
            "tar: error exit delayed from previous errors\n",
            False,
        ),
        (
            1,
            "tar: ./cache/big: File shrank by 10903936 bytes; padding with zeros\n",
            False,
        ),
        (1, "tar: short read\n", True),
        (1, "tar: ./a: file changed as we read it\ntar: ./b: Cannot open\n", True),
        (1, "", True),
        (2, "tar: ./a: file changed as we read it\n", True),
    ],
    ids=[
        "changed",
        "removed-and-changed",
        "busybox-removed",
        "shrank",
        "busybox-short-read",
        "another-warning",
        "silent",
        "exit-2",
    ],
)
def test_files_changing_under_tar_do_not_fail_the_pack(
    returncode: int, stderr: str, failed: bool
) -> None:
    """A file written or deleted while ``tar`` reads is not a failed archive."""
    packing = ExecResult(returncode == 0, returncode, "", stderr)

    assert artifact_transfer._failed(packing) is failed  # pyright: ignore[reportPrivateUsage]


def _extract_fails(cmd: list[str]) -> ExecResult[str] | None:
    if "tar -x" in cmd[2]:
        return ExecResult(False, 2, "", "tar: write error")
    return None


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("failure", ["upload", "extract"])
async def test_verifier_side_failure_is_an_error(tmp_path: Path, failure: str) -> None:
    """An accepted artifact that cannot be restored stops grading."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    agent.path("/app/f").write_text("x", encoding="utf-8")
    if failure == "upload":
        verifier.write_error = ConnectionError("upload failed")
    else:
        verifier.on_exec = _extract_fails

    with pytest.raises(VerifierEnvironmentError, match="/app"):
        await transfer_artifacts(
            agent, verifier, [PlannedArtifact(source="/app")], LIMITS, USERS
        )


@NEEDS_POSIX_HOST
async def test_collect_clock_starts_when_the_transfer_slot_is_taken(
    tmp_path: Path,
) -> None:
    """Waiting for a slot costs nothing; a slow agent only loses its artifact."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    agent.path("/app/f").write_text("x", encoding="utf-8")
    limits = TransferLimits(collect_deadline_sec=0.5)
    artifacts = [PlannedArtifact(source="/app")]

    async def hold_a_slot() -> None:
        async with concurrency(
            artifact_transfer._CONCURRENCY_NAME, MAX_CONCURRENT_TRANSFERS
        ):
            await anyio.sleep(0.8)

    queued: list[ArtifactResult] = []
    async with anyio.create_task_group() as tg:
        for _ in range(MAX_CONCURRENT_TRANSFERS):
            tg.start_soon(hold_a_slot)
        await anyio.sleep(0.1)
        queued = await transfer_artifacts(agent, verifier, artifacts, limits, USERS)
    assert [r.status for r in queued] == ["ok"]

    real_exec = agent.exec

    async def slow_exec(cmd: list[str], **kwargs: object) -> ExecResult[str]:
        if "tar -cf" in cmd[2]:
            await anyio.sleep_forever()
        return await real_exec(cmd, **kwargs)  # type: ignore[arg-type]

    agent.exec = slow_exec  # type: ignore[method-assign]
    with anyio.fail_after(10):
        [slow] = await transfer_artifacts(agent, verifier, artifacts, limits, USERS)
    assert (slow.status, slow.incomplete) == ("failed", True)
    assert "did not finish within 0.5 seconds" in (slow.reason or "")


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("ids", "grader", "expected"),
    [
        (("0", "0"), None, VerifierUsers(housekeeping=None, owner=None)),
        (("0", "0"), "grader", VerifierUsers(housekeeping=None, owner="grader")),
        (("1000", "100"), None, VerifierUsers(housekeeping="root", owner="1000:100")),
        (("1000", "100"), "7", VerifierUsers(housekeeping="root", owner="7")),
    ],
)
async def test_housekeeping_is_root_only_when_the_default_user_is_not(
    tmp_path: Path, ids: tuple[str, str], grader: str | None, expected: VerifierUsers
) -> None:
    """No user switch for a root image; restored files go to the grading user."""
    env = RootedSandbox(tmp_path / "verifier", ids)

    assert await verifier_users(env, grader) == expected

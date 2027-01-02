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
from types import SimpleNamespace

import anyio
import pytest
from helpers import NEEDS_POSIX_HOST, RootedSandbox
from inspect_ai.util import (
    ExecResult,
    LimitExceededError,
    OutputLimitExceededError,
    SandboxEnvironmentLimits,
    concurrency,
    override_sandbox_output_limit,
)
from inspect_harbor._harbor import artifact_transfer
from inspect_harbor._harbor.artifact_transfer import (
    _NAME_COST_BYTES,
    MAX_CONCURRENT_TRANSFERS,
    ArtifactResult,
    TransferLimits,
    VerifierEnvironmentError,
    VerifierUsers,
    _name_cost,
    describe_incomplete,
    planned_skips,
    prepare_log_dirs,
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


def _damaged_second_file(field: slice, value: bytes, *, resum: bool) -> bytes:
    """Three files, with one field of the second file's header overwritten."""
    whole = bytearray(
        _archive(
            _member("./a", data=b"1"),
            _member("./b", data=b"2"),
            _member("./c", data=b"3"),
        )
    )
    # The directory's header, then the first file's header and its data.
    header = whole[1536:2048]
    assert header.startswith(b"./b\0")
    header[field] = value
    if resum:
        header[148:156] = b" " * 8
        header[148:156] = b"%06o\0 " % sum(header)
    whole[1536:2048] = header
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
        _member("./write-only", data=b"w", mode=0o200),
        _member("./open", type=tarfile.DIRTYPE, mode=0o3777),
        _member("./shut", type=tarfile.DIRTYPE, mode=0o000),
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
        "app/out/write-only",
        "app/out/open",
        "app/out/shut",
    ]
    assert members["app/out/link"].linkname == "sub/deep/file.txt"
    assert members["app/out/tool"].mode == 0o755
    assert members["app/out/write-only"].mode == 0o600
    assert members["app/out/open"].mode == 0o755
    assert members["app/out/shut"].mode == 0o700
    assert {(m.uid, m.gid) for m in members.values()} == {(0, 0)}
    assert (result.files, result.bytes, result.skipped_members) == (4, 16, 0)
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
        # ``tarfile`` reads the first file and stops at the second without
        # an error, as if the archive ended there.
        pytest.param(
            _damaged_second_file(slice(148, 156), b"0000000\0", resum=False),
            "refused",
            "header is damaged",
            id="bad-checksum-after-a-member",
        ),
        pytest.param(
            _damaged_second_file(slice(100, 108), b"zzzzzzz\0", resum=True),
            "refused",
            "header is damaged",
            id="bad-mode-after-a-member",
        ),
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
    # One the image already had keeps the mode it had there.
    assert (mode("/kept/dir"), mode("/kept-file")) == (0o750, 0o750)
    assert verifier.path("/kept-file/answer.txt").read_text(encoding="utf-8") == "42"


@NEEDS_POSIX_HOST
async def test_restored_members_keep_their_modes_and_times(tmp_path: Path) -> None:
    """What the agent closed to other users is not opened up in the verifier."""
    agent, verifier = _sandboxes(tmp_path)
    out = agent.path("/app/out")
    modes = {
        "private": 0o700,
        "private/key": 0o600,
        "read-only.txt": 0o400,
        "group": 0o750,
    }
    (out / "private").mkdir(parents=True)
    (out / "group").mkdir()
    (out / "private" / "key").write_text("k", encoding="utf-8")
    (out / "read-only.txt").write_text("r", encoding="utf-8")
    for name, mode in modes.items():
        (out / name).chmod(mode)
    (out / "closed").mkdir()
    (out / "closed").chmod(0o555)
    out.chmod(0o700)
    os.utime(out / "read-only.txt", (1_500_000_000, 1_500_000_000))

    # The host's tar applies the umask here.
    umask = os.umask(0o022)
    try:
        [result] = await transfer_artifacts(
            agent, verifier, [PlannedArtifact(source="/app/out")], LIMITS, USERS
        )
    finally:
        os.umask(umask)

    assert result.status == "ok"
    restored = verifier.path("/app/out")
    assert {
        name: stat.S_IMODE((restored / name).stat().st_mode) for name in modes
    } == modes
    # The owner can always write to a directory, and the artifact's own
    # directory is made for any user to write to.
    assert stat.S_IMODE((restored / "closed").stat().st_mode) == 0o755
    assert stat.S_IMODE(restored.stat().st_mode) == 0o777
    assert (restored / "read-only.txt").stat().st_mtime == 1_500_000_000


@NEEDS_POSIX_HOST
async def test_exclude_does_not_apply_to_a_file_entry(tmp_path: Path) -> None:
    """``exclude`` filters what is inside a directory; a file is moved whole."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    agent.path("/app/answer.txt").write_text("42", encoding="utf-8")

    [result] = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source="/app/answer.txt", exclude=["answer.txt"])],
        LIMITS,
        USERS,
    )

    assert (result.status, result.kind, result.files) == ("ok", "file", 1)
    assert verifier.path("/app/answer.txt").read_text(encoding="utf-8") == "42"


@NEEDS_POSIX_HOST
async def test_artifact_at_tmp_does_not_hold_the_packed_file(tmp_path: Path) -> None:
    """The archive is written in ``/tmp`` while ``tar`` reads that directory."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/tmp/result.txt").write_text("42", encoding="utf-8")

    [result] = await transfer_artifacts(
        agent, verifier, [PlannedArtifact(source="/tmp")], LIMITS, USERS
    )

    assert (result.status, result.files) == ("ok", 1)
    assert [p.name for p in verifier.path("/tmp").iterdir()] == ["result.txt"]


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
    # The verifier's image has its own copy of the path.
    verifier.path("/app").mkdir()
    verifier.path("/app/big").write_text("from the image", encoding="utf-8")

    [result] = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source="/app")],
        TransferLimits(max_bytes=max_bytes),
        USERS,
    )

    assert result.status == status
    assert result.incomplete
    # Nothing was written for an artifact that was not accepted, and the
    # image's copy is not left to be graded in its place.
    assert verifier.writes == []
    assert not list(verifier.path("/app").iterdir())


@NEEDS_POSIX_HOST
async def test_artifact_under_the_cap_is_read_whatever_the_read_limit_is(
    tmp_path: Path,
) -> None:
    """The cap on an artifact is ``max_bytes``, not Inspect's limit on a file read."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    agent.path("/app/big").write_bytes(b"x" * 50_000)
    read_file = agent.read_file

    async def limited(file: str, text: bool = True, **kwargs: object) -> str | bytes:
        # As a provider does: a file over the limit in force is not read.
        if (
            agent.path(file).stat().st_size
            > SandboxEnvironmentLimits.MAX_READ_FILE_SIZE
        ):
            raise OutputLimitExceededError(
                SandboxEnvironmentLimits.MAX_READ_FILE_SIZE_STR, None
            )
        return await read_file(file, text, **kwargs)  # type: ignore[arg-type]

    agent.read_file = limited  # type: ignore[method-assign]

    with override_sandbox_output_limit(10_000, "read_file"):
        [result] = await transfer_artifacts(
            agent,
            verifier,
            [PlannedArtifact(source="/app")],
            TransferLimits(max_bytes=200_000),
            USERS,
        )

    assert (result.status, result.bytes) == ("ok", 50_000)


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("pack", [1, 2], ids=["as-the-default-user", "as-root"])
async def test_sample_limit_reached_while_packing_ends_the_transfer(
    tmp_path: Path, pack: int
) -> None:
    """A limit on the sample is not an artifact that failed to arrive."""
    agent, verifier = _sandboxes(tmp_path)
    packs = 0

    def on_exec(cmd: list[str]) -> ExecResult[str] | Exception | None:
        nonlocal packs
        if "tar -cf" not in cmd[2]:
            return None
        packs += 1
        if packs == pack:
            return LimitExceededError("time", value=2, limit=1)
        # The default user cannot see the path, so root is asked next.
        return ExecResult(False, 45, "1000\n", "")

    agent.on_exec = on_exec

    with pytest.raises(LimitExceededError):
        await transfer_artifacts(
            agent, verifier, [PlannedArtifact(source="/app")], LIMITS, USERS
        )

    assert packs == pack


@NEEDS_POSIX_HOST
async def test_packed_file_is_removed_when_the_transfer_is_cancelled(
    tmp_path: Path,
) -> None:
    """Scoring that is cancelled leaves no archive in the agent's sandbox."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    agent.path("/app/f").write_text("x", encoding="utf-8")
    reading = anyio.Event()
    packed: list[bool] = []

    async def read_forever(file: str, text: bool = True, **kwargs: object) -> bytes:
        packed.append(agent.path(file).is_file())
        reading.set()
        await anyio.sleep_forever()
        return b""

    agent.read_file = read_forever  # type: ignore[method-assign]

    async with anyio.create_task_group() as tg:
        tg.start_soon(
            transfer_artifacts,
            agent,
            verifier,
            [PlannedArtifact(source="/app")],
            LIMITS,
            USERS,
        )
        with anyio.fail_after(10):
            await reading.wait()
        tg.cancel_scope.cancel()

    assert packed == [True]
    assert list(agent.path("/tmp").glob(".inspect-harbor-artifact-*")) == []


@NEEDS_POSIX_HOST
async def test_rebuilding_is_given_up_at_the_collect_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive is rebuilt in a thread, which only the clock it reads stops."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    agent.path("/app/f").write_text("x", encoding="utf-8")
    # A clock on which each reading is hours after the one before.
    readings = itertools.count(step=10_000)
    monkeypatch.setattr(
        artifact_transfer, "time", SimpleNamespace(monotonic=lambda: next(readings))
    )

    [result] = await transfer_artifacts(
        agent, verifier, [PlannedArtifact(source="/app")], LIMITS, USERS
    )

    assert (result.status, result.reason) == (
        "refused",
        "the archive took too long to read",
    )


@NEEDS_POSIX_HOST
async def test_place_of_an_artifact_that_did_not_arrive_is_cleared(
    tmp_path: Path,
) -> None:
    """What the verifier's image holds there is not the agent's work."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    os.symlink("/etc/hostname", agent.path("/app/linked.txt"))
    for name in ("result.txt", "linked.txt"):
        verifier.path(f"/app/{name}").parent.mkdir(exist_ok=True)
        verifier.path(f"/app/{name}").write_text("from the image", encoding="utf-8")
    verifier.path("/app/data").mkdir()
    verifier.path("/app/data/a.txt").write_text("from the image", encoding="utf-8")
    verifier.path("/app/untouched.txt").write_text("kept", encoding="utf-8")

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/app/result.txt"),
            PlannedArtifact(source="/app/data"),
            PlannedArtifact(source="/app/linked.txt"),
        ],
        LIMITS,
        USERS,
    )

    assert [r.status for r in results] == ["missing", "missing", "refused"]
    # A directory is emptied and kept: it may be a mount point, or where the
    # test script starts.
    assert sorted(p.name for p in verifier.path("/app").iterdir()) == [
        "data",
        "untouched.txt",
    ]
    assert not list(verifier.path("/app/data").iterdir())


@NEEDS_POSIX_HOST
async def test_refused_entry_inside_an_earlier_artifact_leaves_that_one_whole(
    tmp_path: Path,
) -> None:
    """What an earlier artifact restored there is the agent's own content."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    agent.path("/app/real.txt").write_text("42", encoding="utf-8")
    os.symlink("real.txt", agent.path("/app/l.txt"))

    app, link = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source="/app"), PlannedArtifact(source="/app/l.txt")],
        LIMITS,
        USERS,
    )

    assert (app.status, link.status) == ("ok", "refused")
    assert os.readlink(verifier.path("/app/l.txt")) == "real.txt"


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("exclude", "lost"),
    [
        pytest.param(["out"], "removed", id="left-out-of-the-later-one"),
        pytest.param(
            ["result.txt"],
            "1 of its 2 members were removed",
            id="one-file-left-out-of-the-later-one",
        ),
        pytest.param([], None, id="brought-back-by-the-later-one"),
    ],
)
async def test_artifact_removed_by_a_later_one_is_reported(
    tmp_path: Path, exclude: list[str], lost: str | None
) -> None:
    """A later entry that contains an earlier one empties its place first."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/out").mkdir(parents=True)
    agent.path("/app/out/result.txt").write_text("42", encoding="utf-8")
    agent.path("/app/out/log.txt").write_text("done", encoding="utf-8")
    agent.path("/app/main.py").write_text("pass", encoding="utf-8")

    first, second = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/app/out"),
            PlannedArtifact(source="/app", exclude=exclude),
        ],
        LIMITS,
        USERS,
    )

    assert second.status == "ok"
    assert verifier.path("/app/out/result.txt").exists() is (lost is None)
    assert first.incomplete is (lost is not None)
    assert first.status == ("failed" if lost else "ok")
    if lost:
        assert first.reason == (
            f"{lost} from the verifier when a later entry replaced what was at /app"
        )
        assert "/app/out (failed" in (describe_incomplete([first, second]) or "")


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("sources", "exclude", "statuses"),
    [
        pytest.param(
            ["/app/out", "/app/out"],
            ["answer.txt"],
            ["failed", "ok"],
            id="same-source",
        ),
        pytest.param(
            ["/app", "/app/out"], ["answer.txt"], ["failed", "ok"], id="later-child"
        ),
        pytest.param(
            ["/app", "/app", "/app/out"],
            ["answer.txt"],
            ["failed", "failed", "ok"],
            id="later-child-of-two",
        ),
        pytest.param(
            ["/app/out", "/app/out"],
            ["answer.txt", "log.log"],
            ["failed", "empty"],
            id="all-of-it",
        ),
        pytest.param(["/app", "/app/out"], [], ["ok", "ok"], id="brought-again"),
    ],
)
async def test_what_a_later_entry_at_or_inside_an_earlier_one_removes_is_reported(
    tmp_path: Path, sources: list[str], exclude: list[str], statuses: list[str]
) -> None:
    """Any later entry empties its place first, wherever it lies.

    What the entries lost is worked out after the last one, from what each
    brought, so an equal source and a later child count like a later parent.
    """
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/out").mkdir(parents=True)
    agent.path("/app/out/answer.txt").write_text("42", encoding="utf-8")
    agent.path("/app/out/log.log").write_text("done", encoding="utf-8")
    *earlier, last = sources

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            *(
                PlannedArtifact(source=s, destination=f"d{n}")
                for n, s in enumerate(earlier)
            ),
            PlannedArtifact(source=last, destination="last", exclude=exclude),
        ],
        LIMITS,
        USERS,
    )

    assert [r.status for r in results] == statuses
    assert verifier.path("/app/out/answer.txt").exists() is (not exclude)
    lost = "removed" if len(exclude) == 2 else "1 of its 2 members were removed"
    for result in results[:-1]:
        assert result.incomplete is bool(exclude)
        if exclude:
            assert result.reason == (
                f"{lost} from the verifier when a later entry replaced what was "
                "at /app/out"
            )


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("workdir", [None, "/app/out"])
async def test_empty_directories_removed_by_a_later_entry_are_reported(
    tmp_path: Path, workdir: str | None
) -> None:
    """An entry without files is lost with its place, working directory or not.

    The working directory made again at that place did not come from the
    agent.
    """
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/out/sub").mkdir(parents=True)
    agent.path("/app/main.py").write_text("pass", encoding="utf-8")
    verifier.path("/app/out").mkdir(parents=True)

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/app/out"),
            PlannedArtifact(source="/app", exclude=["out"]),
        ],
        LIMITS,
        USERS,
        workdir,
    )

    assert [r.status for r in results] == ["failed", "ok"]
    assert results[0].reason == (
        "removed from the verifier when a later entry replaced what was at /app"
    )
    assert verifier.path("/app/out").is_dir() is (workdir is not None)


@NEEDS_POSIX_HOST
async def test_cleared_place_does_not_vouch_for_an_entry_inside_it(
    tmp_path: Path,
) -> None:
    """Nothing arrives with an entry that was itself refused."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/out").mkdir(parents=True)
    for name in "abcd":
        agent.path(f"/app/out/{name}").write_text(name, encoding="utf-8")

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/app"),
            PlannedArtifact(source="/app/out", skip_reason=SKIP_CLAIM_CONFLICT),
            PlannedArtifact(source="/app/out"),
        ],
        TransferLimits(max_members=3),
        USERS,
        "/app/out",
    )

    assert [r.status for r in results] == ["too_large", "missing", "too_large"]
    assert results[1].redundant is False


@NEEDS_POSIX_HOST
async def test_empty_directory_outlives_a_same_source_entry_that_is_refused(
    tmp_path: Path,
) -> None:
    """Clearing a place keeps the directory, which is all an empty entry brought."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/out").mkdir(parents=True)
    for name in "abc":
        agent.path(f"/app/out/{name}").write_text(name, encoding="utf-8")

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(
                source="/app/out", destination="a", exclude=["a", "b", "c"]
            ),
            PlannedArtifact(source="/app/out", destination="b"),
        ],
        TransferLimits(max_members=3),
        USERS,
    )

    assert [r.status for r in results] == ["empty", "too_large"]
    assert verifier.path("/app/out").is_dir()


@NEEDS_POSIX_HOST
async def test_loss_names_the_entry_that_took_the_missing_member(
    tmp_path: Path,
) -> None:
    """A later entry that brought back all it took is not the one named."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/out/sub").mkdir(parents=True)
    agent.path("/app/out/answer.txt").write_text("42", encoding="utf-8")
    agent.path("/app/out/sub/deep.txt").write_text("x", encoding="utf-8")

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/app", destination="a"),
            PlannedArtifact(source="/app/out", destination="b", exclude=["answer.txt"]),
            PlannedArtifact(source="/app/out/sub", destination="c"),
        ],
        LIMITS,
        USERS,
    )

    assert [r.status for r in results] == ["failed", "ok", "ok"]
    assert results[0].reason == (
        "1 of its 2 members were removed from the verifier when a later entry "
        "replaced what was at /app/out"
    )


@NEEDS_POSIX_HOST
async def test_working_directory_is_there_whenever_a_file_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider may write files from the image's working directory.

    Emptying an artifact's place removes a working directory inside it, so
    the archive is written first and the directory is made again afterwards.
    """
    agent, verifier = _sandboxes(tmp_path)
    for name in ("out", "more"):
        agent.path(f"/app/{name}").mkdir(parents=True)
        agent.path(f"/app/{name}/result.txt").write_text("42", encoding="utf-8")
    workdir = verifier.path("/app/out/project")
    workdir.mkdir(parents=True)
    there: list[bool] = []
    write_file = verifier.write_file

    async def recording(
        file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        there.append(workdir.is_dir())
        await write_file(file, contents, user=user)

    monkeypatch.setattr(verifier, "write_file", recording)

    results = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source="/app/out"), PlannedArtifact(source="/app/more")],
        LIMITS,
        USERS,
        "/app/out/project",
    )

    assert [r.status for r in results] == ["ok", "ok"]
    assert there == [True, True]
    assert list(workdir.iterdir()) == []


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("entries", "written"),
    [
        pytest.param(["/app/out", "/app/out/project"], False, id="the-directory"),
        pytest.param(["/app/out", "/app/out/project"], True, id="written"),
        pytest.param(["/app", "/app/out"], False, id="its-parent"),
    ],
)
async def test_working_directory_made_again_is_not_taken_for_an_artifact(
    tmp_path: Path, entries: list[str], written: bool
) -> None:
    """An entry counted as part of an earlier one must have come with it."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir(parents=True)
    agent.path("/app/main.py").write_text("pass", encoding="utf-8")
    if entries[0] == "/app/out" or written:
        agent.path("/app/out").mkdir()
    if written:
        agent.path("/app/out/project").mkdir()
    verifier.path("/app/out/project").mkdir(parents=True)

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source=entries[0]),
            PlannedArtifact(source=entries[1], skip_reason=SKIP_CLAIM_CONFLICT),
        ],
        LIMITS,
        USERS,
        "/app/out/project",
    )

    assert verifier.path("/app/out/project").is_dir()
    assert results[1].redundant is written
    assert results[1].status == ("skipped" if written else "missing")
    assert (describe_incomplete(results) is None) is written


@NEEDS_POSIX_HOST
async def test_entry_that_changes_nothing_does_not_vouch_for_one_inside_it(
    tmp_path: Path,
) -> None:
    """A later entry that never arrived leaves the made-again directory alone."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir(parents=True)
    agent.path("/app/main.py").write_text("pass", encoding="utf-8")
    verifier.path("/app/out/project").mkdir(parents=True)

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/app"),
            PlannedArtifact(source="/app/out", destination="x"),
            PlannedArtifact(source="/app/out/project", skip_reason=SKIP_CLAIM_CONFLICT),
        ],
        LIMITS,
        USERS,
        "/app/out/project",
    )

    assert [r.status for r in results] == ["ok", "missing", "missing"]
    assert results[2].redundant is False


@NEEDS_POSIX_HOST
async def test_archive_is_written_after_the_place_is_emptied_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only an artifact that holds the working directory is staged first."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/out").mkdir(parents=True)
    agent.path("/app/out/result.txt").write_text("42", encoding="utf-8")
    image_copy = verifier.path("/app/out/image.txt")
    image_copy.parent.mkdir(parents=True)
    image_copy.write_text("from the image", encoding="utf-8")
    emptied: list[bool] = []
    write_file = verifier.write_file

    async def recording(
        file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        emptied.append(not image_copy.exists())
        await write_file(file, contents, user=user)

    monkeypatch.setattr(verifier, "write_file", recording)

    [result] = await transfer_artifacts(
        agent, verifier, [PlannedArtifact(source="/app/out")], LIMITS, USERS, "/srv"
    )

    assert result.status == "ok"
    assert emptied == [True]


@NEEDS_POSIX_HOST
async def test_source_listed_twice_is_reported_twice_when_a_later_one_removes_it(
    tmp_path: Path,
) -> None:
    """Two entries may name one source when they claim different places."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/out").mkdir(parents=True)
    agent.path("/app/out/log.txt").write_text("done", encoding="utf-8")

    first, second, third = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/app/out", destination="one"),
            PlannedArtifact(source="/app/out", destination="two"),
            PlannedArtifact(source="/app", destination="three", exclude=["log.txt"]),
        ],
        LIMITS,
        USERS,
    )

    assert (first.status, second.status, third.status) == ("failed", "failed", "ok")


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("written", [True, False])
async def test_entry_inside_an_earlier_one_is_reported_when_it_is_not_there(
    tmp_path: Path, written: bool
) -> None:
    """A file counted as part of a collected directory must be in it."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/logs/artifacts").mkdir(parents=True)
    agent.path("/logs/artifacts/note.txt").write_text("n", encoding="utf-8")
    if written:
        agent.path("/logs/artifacts/model.patch").write_text("p", encoding="utf-8")

    _, patch = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/logs/artifacts"),
            PlannedArtifact(
                source="/logs/artifacts/model.patch", skip_reason=SKIP_CLAIM_CONFLICT
            ),
        ],
        LIMITS,
        USERS,
    )

    assert patch.incomplete is not written
    assert patch.status == ("skipped" if written else "missing")
    assert patch.redundant is written


@NEEDS_POSIX_HOST
async def test_verifier_log_directory_that_is_a_link_is_refused(
    tmp_path: Path,
) -> None:
    """The reward would be read from wherever the image's link leads."""
    _, verifier = _sandboxes(tmp_path)
    verifier.path("/opt/held").mkdir(parents=True)
    verifier.path("/opt/held/reward.txt").write_text("1", encoding="utf-8")
    verifier.path("/logs").mkdir()
    os.symlink(verifier.path("/opt/held"), verifier.path("/logs/verifier"))

    with pytest.raises(VerifierEnvironmentError, match="is a symbolic link"):
        await prepare_log_dirs(verifier, USERS)

    assert verifier.path("/opt/held/reward.txt").exists()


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
    ("source", "linked", "locked", "expected"),
    [
        # A directory the default user cannot enter: only root sees the file.
        ("/app/out/answer.txt", None, "/app/out", "ok"),
        ("/app/out/answer.txt", "/app/out", "/secret", "missing"),
        ("/app/out/deep/answer.txt", "/app/out", "/secret", "missing"),
        ("/app/out/deep", "/app/out", "/secret", "missing"),
        # A file the default user can see and not read.
        ("/app/out/answer.txt", "/app/out", "/secret/answer.txt", "failed"),
        ("/app/out/deep", "/app/out", "/secret/deep/answer.txt", "failed"),
    ],
)
async def test_root_does_not_pack_through_a_link_above_the_artifact(
    tmp_path: Path, source: str, linked: str | None, locked: str, expected: str
) -> None:
    """Root reads what the default user cannot, so it follows no link to get there."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app").mkdir()
    held = "/secret" if linked else "/app/out"
    agent.path(f"{held}/deep").mkdir(parents=True)
    agent.path(f"{held}/answer.txt").write_text("root only", encoding="utf-8")
    agent.path(f"{held}/deep/answer.txt").write_text("root only", encoding="utf-8")
    if linked:
        agent.path(linked).symlink_to(agent.path("/secret"))
    mode = stat.S_IMODE(agent.path(locked).stat().st_mode)
    agent.path(locked).chmod(0)
    packs = 0

    def on_exec(cmd: list[str]) -> None:
        nonlocal packs
        if "tar -cf" in cmd[2]:
            packs += 1
            if packs == 2:
                # The fake runs every command as one user; stand in for root.
                agent.path(locked).chmod(mode)

    agent.on_exec = on_exec

    [result] = await transfer_artifacts(
        agent, verifier, [PlannedArtifact(source=source)], LIMITS, USERS
    )

    assert [user for cmd, user in agent.calls if "tar -cf" in cmd[2]] == [None, "root"]
    assert result.status == expected, result.reason
    if expected == "ok":
        assert verifier.path(source).read_text(encoding="utf-8") == "root only"
    else:
        assert not verifier.path("/app").exists()
        wanted = "default user can see" if expected == "missing" else "ermission denied"
        assert wanted in (result.reason or "")
    assert list(agent.path("/tmp").glob(".inspect-harbor-artifact-*")) == []


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("who", ["echo 0", "exit 127"], ids=["root", "id-missing"])
@pytest.mark.parametrize(
    ("source", "linked", "expected"),
    [
        ("/app/out/answer.txt", None, "ok"),
        ("/app/out/deep", None, "ok"),
        ("/app/out/answer.txt", "/app/out", "refused"),
        ("/app/out/deep/answer.txt", "/app/out", "refused"),
        ("/app/out/deep", "/app/out", "refused"),
    ],
)
async def test_default_user_that_is_root_does_not_pack_through_a_link_either(
    tmp_path: Path, who: str, source: str, linked: str | None, expected: str
) -> None:
    """An image's default user may be root while the agent ran as another user.

    One that cannot say who it is is taken for root.
    """
    agent, verifier = _sandboxes(tmp_path)
    agent.shim("id", f"#!/bin/sh\n{who}\n")
    agent.path("/app").mkdir()
    held = "/secret" if linked else "/app/out"
    agent.path(f"{held}/deep").mkdir(parents=True)
    agent.path(f"{held}/answer.txt").write_text("root only", encoding="utf-8")
    agent.path(f"{held}/deep/answer.txt").write_text("root only", encoding="utf-8")
    if linked:
        agent.path(linked).symlink_to(agent.path("/secret"))

    [result] = await transfer_artifacts(
        agent, verifier, [PlannedArtifact(source=source)], LIMITS, USERS
    )

    # Packed once, as the default user: there is no one to try after root.
    assert [user for cmd, user in agent.calls if "tar -cf" in cmd[2]] == [None]
    assert result.status == expected, result.reason
    if expected == "ok":
        answer = source if source.endswith(".txt") else f"{source}/answer.txt"
        assert verifier.path(answer).read_text(encoding="utf-8") == "root only"
    else:
        assert not verifier.path("/app").exists()
        assert "symbolic link" in (result.reason or "")
    assert list(agent.path("/tmp").glob(".inspect-harbor-artifact-*")) == []


_SWAP_FOREVER = """\
import ctypes, sys
libc = ctypes.CDLL(None)
while True:
    libc.renameat2(-100, sys.argv[1].encode(), -100, sys.argv[2].encode(), 2)
"""


@pytest.mark.skipif(sys.platform != "linux", reason="uses renameat2 to swap paths")
@pytest.mark.parametrize("shell", ["sh", "bash", "dash"])
@pytest.mark.parametrize("name", ["answer.txt", "deep"])
def test_root_packing_holds_while_the_directory_is_swapped_for_a_link(
    tmp_path: Path, shell: str, name: str
) -> None:
    """A link put in the directory's place mid-way is never packed through."""
    if shutil.which(shell) is None:
        pytest.skip(f"{shell} is not installed")
    tmp_path = tmp_path.resolve()
    for held, text in (("app/out", "agent"), ("secret", "root only")):
        (tmp_path / held / "deep").mkdir(parents=True)
        (tmp_path / held / "answer.txt").write_text(text, encoding="utf-8")
        (tmp_path / held / "deep" / "answer.txt").write_text(text, encoding="utf-8")
    out, link = tmp_path / "app/out", tmp_path / "app/link"
    link.symlink_to(tmp_path / "secret")
    packed = tmp_path / "packed.tar"
    swapping = subprocess.Popen(
        [sys.executable, "-c", _SWAP_FOREVER, str(out), str(link)]
    )
    try:
        outcomes: set[int] = set()
        for _ in range(400):
            done = subprocess.run(
                [shell, "-c", artifact_transfer._ROOT_PACK_SCRIPT, "sh"]
                + [str(out / name), str(out), name, str(packed), "100000"],
                capture_output=True,
                check=False,
            )
            outcomes.add(done.returncode)
            if done.returncode == 0:
                with tarfile.open(packed) as archive:
                    for member in archive:
                        if member.isfile():
                            content = archive.extractfile(member)
                            assert content is not None
                            assert content.read() == b"agent"
        swapped = swapping.poll() is None
    finally:
        swapping.kill()
        swapping.wait()
    if not swapped or outcomes == {0}:
        pytest.skip("paths cannot be exchanged here")
    # Both sides of the swap were met, or the loop proved nothing.
    assert {0, 47} <= outcomes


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
    # No step in the agent's sandbox is started in the image's directory.
    agent.start_dir = "/removed-by-the-agent"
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
        (
            1,
            "tar: ./sock: socket ignored\ntar: ./grow.log: file changed as we read it\n",
            False,
        ),
        (
            1,
            "tar: out/f7: No such file or directory\n"
            "tar: out/sock: socket ignored\n"
            "tar: error exit delayed from previous errors\n",
            False,
        ),
        (1, "tar: ./sock: socket ignored\n", True),
        (1, "tar: ./sock: socket ignored\ntar: ./b: Cannot open\n", True),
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
        "socket-and-changed",
        "busybox-socket-and-removed",
        "socket-alone",
        "socket-and-another-warning",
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
@pytest.mark.parametrize(
    ("in_agent", "script", "doing"),
    [
        pytest.param(
            True,
            artifact_transfer._EXTRACT_SCRIPT,
            "Restoring artifact /app",
            id="restore",
        ),
        pytest.param(
            False,
            artifact_transfer._CLEAR_SCRIPT,
            "Clearing the place of artifact /app",
            id="clear",
        ),
    ],
)
async def test_verifier_step_that_does_not_finish_is_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_agent: bool,
    script: str,
    doing: str,
) -> None:
    """A place left half restored or half cleared must not be graded."""
    monkeypatch.setattr(artifact_transfer, "_RESTORE_TIMEOUT_SEC", 0.2)
    agent, verifier = _sandboxes(tmp_path)
    if in_agent:
        agent.path("/app").mkdir()
        agent.path("/app/f").write_text("x", encoding="utf-8")
    real_exec = verifier.exec

    async def slow_exec(cmd: list[str], **kwargs: object) -> ExecResult[str]:
        if cmd[2] == script:
            await anyio.sleep_forever()
        return await real_exec(cmd, **kwargs)  # type: ignore[arg-type]

    verifier.exec = slow_exec  # type: ignore[method-assign]

    with (
        anyio.fail_after(10),
        pytest.raises(
            VerifierEnvironmentError,
            match=f"{doing} in the verifier sandbox did not finish within 0.2 seconds",
        ),
    ):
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
    asked = 0.0
    first_command: list[float] = []
    async with anyio.create_task_group() as tg:
        for _ in range(MAX_CONCURRENT_TRANSFERS):
            tg.start_soon(hold_a_slot)
        await anyio.sleep(0.1)
        asked = anyio.current_time()
        agent.on_exec = lambda cmd: first_command.append(anyio.current_time())
        queued = await transfer_artifacts(agent, verifier, artifacts, limits, USERS)
    assert [r.status for r in queued] == ["ok"]
    # Nothing was run in the agent's sandbox until a slot was free.
    assert first_command[0] - asked >= 0.5
    agent.on_exec = lambda cmd: None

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


@NEEDS_POSIX_HOST
async def test_entry_that_lost_its_destination_leaves_no_copy_from_the_image(
    tmp_path: Path,
) -> None:
    """Like any entry that does not arrive; what the agent's artifacts put stays."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/out").mkdir()
    agent.path("/out/answer.txt").write_text("42", encoding="utf-8")
    verifier.path("/other").mkdir()
    verifier.path("/other/answer.txt").write_text("image", encoding="utf-8")
    agent.path("/around/in").mkdir(parents=True)
    agent.path("/around/in/answer.txt").write_text("42", encoding="utf-8")

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/out", destination="same"),
            PlannedArtifact(
                source="/other", destination="same", skip_reason=SKIP_CLAIM_CONFLICT
            ),
            PlannedArtifact(
                source="/out/answer.txt",
                destination="same",
                skip_reason=SKIP_CLAIM_CONFLICT,
            ),
            PlannedArtifact(source="/around/in", destination="in"),
            PlannedArtifact(
                source="/around", destination="in", skip_reason=SKIP_CLAIM_CONFLICT
            ),
        ],
        LIMITS,
        USERS,
    )

    assert [r.status for r in results] == ["ok", "skipped", "skipped", "ok", "skipped"]
    assert verifier.path("/around/in/answer.txt").read_text(encoding="utf-8") == "42"
    assert list(verifier.path("/other").iterdir()) == []
    assert verifier.path("/out/answer.txt").read_text(encoding="utf-8") == "42"


@NEEDS_POSIX_HOST
@pytest.mark.parametrize("spelling", ["/work/project", "//work/project"])
async def test_working_directory_in_a_cleared_place_is_made_again_for_the_grader(
    tmp_path: Path, spelling: str
) -> None:
    """The image's working directory may lie where an entry lost its destination."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/out").mkdir()
    agent.path("/out/answer.txt").write_text("42", encoding="utf-8")
    workdir = verifier.path("/work/project")
    workdir.mkdir(parents=True)
    (workdir / "image.txt").write_text("from the image", encoding="utf-8")

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/out", destination="same"),
            PlannedArtifact(
                source="/work", destination="same", skip_reason=SKIP_CLAIM_CONFLICT
            ),
        ],
        LIMITS,
        USERS,
        spelling,
    )

    assert [r.status for r in results] == ["ok", "skipped"]
    assert workdir.is_dir() and list(workdir.iterdir()) == []
    assert any(c.startswith("1000:1000 -- ") for c in verifier.chowns)


@NEEDS_POSIX_HOST
async def test_member_names_of_all_entries_are_capped_together(tmp_path: Path) -> None:
    """Names are kept until the last entry, whatever little the files hold."""
    agent, verifier = _sandboxes(tmp_path)
    for top in "abc":
        agent.path(f"/{top}").mkdir()
        for n in range(10):
            agent.path(f"/{top}/f{n}").touch()
    agent.path("/d").mkdir()
    agent.path("/d/f").touch()
    verifier.path("/c").mkdir()
    verifier.path("/c/image.txt").write_text("from the image", encoding="utf-8")

    # Ten names of four characters count as 4040 bytes: two such entries are
    # within 11000 bytes, a third is not, and one more name is.
    results = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source=f"/{top}") for top in "abcd"],
        TransferLimits(max_bytes=11_000),
        USERS,
    )

    assert [r.status for r in results] == ["ok", "ok", "too_large", "ok"]
    assert results[2].reason == (
        "the names of the members moved for this scoring call take over 11000 "
        "bytes with this entry's"
    )
    assert list(verifier.path("/c").iterdir()) == []
    assert verifier.path("/b/f9").is_file() and verifier.path("/d/f").is_file()


@NEEDS_POSIX_HOST
async def test_entry_over_the_name_cap_leaves_what_an_earlier_one_had_there(
    tmp_path: Path,
) -> None:
    """Inside an earlier artifact the content is the agent's, and stays."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/a/sub").mkdir(parents=True)
    for n in range(12):
        agent.path(f"/a/sub/{'f' * 59}{n}").touch()

    # Either entry's names count as about 6000 bytes: one fits in 11000 bytes,
    # which also holds its archive, and both do not.
    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/a", destination="first"),
            PlannedArtifact(source="/a/sub", destination="second"),
        ],
        TransferLimits(max_bytes=11_000),
        USERS,
    )

    assert [r.status for r in results] == ["ok", "too_large"]
    assert len(list(verifier.path("/a/sub").iterdir())) == 12


@NEEDS_POSIX_HOST
async def test_names_that_count_exactly_the_cap_are_within_it(tmp_path: Path) -> None:
    """The count may reach the cap; one more name passes it."""
    agent, verifier = _sandboxes(tmp_path)
    names = {"a": [f"f{n}" for n in range(10)], "b": [f"f{n}" for n in range(10)]}
    names["e"] = ["g" * 14 + str(n) for n in range(6)] + ["g" * 16]
    names["d"] = ["f"]
    for top, files in names.items():
        agent.path(f"/{top}").mkdir()
        for name in files:
            agent.path(f"/{top}/{name}").touch()
    cost = sum(
        _name_cost(name)
        for top in "abe"
        for name in [top, *(f"{top}/{name}" for name in names[top])]
    )

    results = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source=f"/{top}") for top in "abed"],
        TransferLimits(max_bytes=12_203),
        USERS,
    )

    assert cost == 12_203
    assert [r.status for r in results] == ["ok", "ok", "ok", "too_large"]


@NEEDS_POSIX_HOST
async def test_one_entry_whose_names_pass_the_cap_is_not_transferred(
    tmp_path: Path,
) -> None:
    """Its archive fits the cap and the count of its names does not."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/a").mkdir()
    for n in range(1100):
        agent.path(f"/a/{'\u00e9' * 36}{n:04}").touch()

    [result] = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source="/a")],
        TransferLimits(max_bytes=600_000),
        USERS,
    )

    assert result.status == "too_large" and "the names" in (result.reason or "")
    assert not verifier.path("/a").exists()
    assert verifier.chowns == []


@NEEDS_POSIX_HOST
async def test_entry_over_the_name_cap_clears_an_earlier_one_inside_it(
    tmp_path: Path,
) -> None:
    """Its place is cleared, as for an entry whose archive is over the cap."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/a/sub").mkdir(parents=True)
    for n in range(12):
        agent.path(f"/a/sub/{'f' * 59}{n}").touch()

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/a/sub", destination="second"),
            PlannedArtifact(source="/a", destination="first"),
        ],
        TransferLimits(max_bytes=11_000),
        USERS,
    )

    assert [r.status for r in results] == ["failed", "too_large"]
    assert not verifier.path("/a/sub").exists()


@NEEDS_POSIX_HOST
async def test_file_entry_counts_once_and_a_missing_one_not_at_all(
    tmp_path: Path,
) -> None:
    """A file entry's only name is its own path."""
    agent, verifier = _sandboxes(tmp_path)
    for n in range(30):
        agent.path(f"/s{n:02}.txt").touch()
    sources = [f"/missing{n}" for n in range(5)] + [f"/s{n:02}.txt" for n in range(30)]

    results = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source=source) for source in sources],
        TransferLimits(max_bytes=11_000),
        USERS,
    )

    # 407 bytes each: 27 are within 11000 bytes.
    assert [r.status for r in results].count("too_large") == 3
    assert [r.status for r in results[32:]] == ["too_large"] * 3


@NEEDS_POSIX_HOST
async def test_an_entry_own_path_counts_as_a_name(tmp_path: Path) -> None:
    """An empty directory brings one name: its own."""
    agent, verifier = _sandboxes(tmp_path)
    for n in range(30):
        agent.path(f"/d{n:02}").mkdir()

    results = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source=f"/d{n:02}") for n in range(30)],
        TransferLimits(max_bytes=11_000),
        USERS,
    )

    # 403 bytes each: 27 are within 11000 bytes.
    assert [r.status for r in results].count("too_large") == 3
    assert [r.status for r in results[27:]] == ["too_large"] * 3


def test_name_with_a_character_outside_ascii_counts_four_times() -> None:
    """Such a string may take four bytes a character in memory."""
    assert _name_cost("a" * 100) == 100 + _NAME_COST_BYTES
    assert _name_cost("a" * 99 + "\U0001f600") == 400 + _NAME_COST_BYTES


@NEEDS_POSIX_HOST
async def test_working_directory_inside_an_artifact_is_made_again_however_spelled(
    tmp_path: Path,
) -> None:
    """The image's directory is compared with the artifact in one spelling."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/c").mkdir()
    agent.path("/c/f").touch()
    verifier.path("/c/work").mkdir(parents=True)

    await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source="/c")],
        LIMITS,
        USERS,
        "//c/work",
    )

    assert verifier.path("/c/work").is_dir()


@NEEDS_POSIX_HOST
async def test_directory_kept_by_a_clearing_still_counts_for_the_entry_that_brought_it(
    tmp_path: Path,
) -> None:
    """A place that is cleared is emptied and kept, so its directory is not lost."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/out").mkdir(parents=True)
    agent.path("/app/out/big").write_bytes(b"x" * 50_000)

    results = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/app", destination="a", exclude=["big"]),
            PlannedArtifact(source="/app", destination="b"),
            PlannedArtifact(source="/app/out", destination="c", exclude=["big"]),
            PlannedArtifact(source="/app/out", destination="d"),
        ],
        TransferLimits(max_bytes=20_000),
        USERS,
    )

    assert [r.status for r in results] == ["ok", "too_large", "empty", "too_large"]
    assert not results[0].incomplete
    assert list(verifier.path("/app/out").iterdir()) == []


@NEEDS_POSIX_HOST
async def test_empty_directory_a_later_entry_did_not_bring_is_reported(
    tmp_path: Path,
) -> None:
    """An empty directory is evidence as a file is."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/out/empty").mkdir(parents=True)
    agent.path("/out/answer.txt").write_text("42", encoding="utf-8")

    first, second = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/out", destination="a"),
            PlannedArtifact(source="/out", destination="b", exclude=["empty"]),
        ],
        LIMITS,
        USERS,
    )

    assert not verifier.path("/out/empty").exists()
    assert (first.status, second.status) == ("failed", "ok")
    assert first.reason == (
        "1 of its 2 members were removed from the verifier when a later entry "
        "replaced what was at /out"
    )


@NEEDS_POSIX_HOST
async def test_entry_lost_to_a_later_one_that_did_not_arrive_says_so(
    tmp_path: Path,
) -> None:
    """The place of an entry that is not transferred is cleared, earlier files too."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/out").mkdir(parents=True)
    agent.path("/app/out/answer.txt").write_text("42", encoding="utf-8")
    for n in range(5):
        agent.path(f"/app/f{n}").write_text("x", encoding="utf-8")

    first, second = await transfer_artifacts(
        agent,
        verifier,
        [PlannedArtifact(source="/app/out"), PlannedArtifact(source="/app")],
        TransferLimits(max_members=3),
        USERS,
    )

    assert (first.status, second.status) == ("failed", "too_large")
    assert first.reason == (
        "removed from the verifier when the place of a later entry that was "
        "not transferred, /app, was cleared"
    )


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("first_exclude", "second", "log"),
    [
        pytest.param((), "/app/logs", False, id="empty-directory-listed-again"),
        pytest.param(("*.log",), "/app/logs", True, id="directory-emptied-by-exclude"),
        pytest.param(("*.log",), "/app", True, id="same-source-without-the-exclude"),
    ],
)
async def test_directory_a_later_entry_puts_back_is_not_a_loss(
    tmp_path: Path, first_exclude: tuple[str, ...], second: str, log: bool
) -> None:
    """A directory the earlier entry brought empty is still there, filled or not."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/app/logs").mkdir(parents=True)
    agent.path("/app/answer.txt").write_text("42", encoding="utf-8")
    if log:
        agent.path("/app/logs/run.log").write_text("ran", encoding="utf-8")

    first, later = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(
                source="/app", destination="a", exclude=list(first_exclude)
            ),
            PlannedArtifact(source=second, destination="b"),
        ],
        LIMITS,
        USERS,
    )

    assert (first.status, first.incomplete) == ("ok", False)
    assert later.status == ("ok" if log else "empty")
    assert verifier.path("/app/answer.txt").is_file()
    assert verifier.path("/app/logs").is_dir()


@NEEDS_POSIX_HOST
async def test_loss_is_laid_to_the_entry_that_took_it_when_a_source_is_listed_twice(
    tmp_path: Path,
) -> None:
    """An entry that was cleared earlier is not blamed for what a later one replaced."""
    agent, verifier = _sandboxes(tmp_path)
    agent.path("/a/b/c").mkdir(parents=True)
    agent.path("/a/b/c/keep.txt").write_text("42", encoding="utf-8")
    for n in range(3):
        agent.path(f"/a/b/f{n}").write_text("x", encoding="utf-8")

    whole, inner, filtered = await transfer_artifacts(
        agent,
        verifier,
        [
            PlannedArtifact(source="/a/b", destination="whole"),
            PlannedArtifact(source="/a/b/c", destination="inner"),
            PlannedArtifact(source="/a/b", destination="filtered", exclude=["c"]),
        ],
        TransferLimits(max_members=4),
        USERS,
    )

    assert (whole.status, inner.status, filtered.status) == (
        "too_large",
        "failed",
        "ok",
    )
    assert inner.reason == (
        "removed from the verifier when a later entry replaced what was at /a/b"
    )

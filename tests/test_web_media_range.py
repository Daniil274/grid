"""Byte ranges, ETags and media types of workspace files - and MP4 probing.

A video a chat shows plays from this server: the browser asks for a byte range,
seeks, and asks again. So the download of a workspace file must answer like a
static file server does (``206``, ``Content-Range``, ``416``, ``HEAD``,
``If-Range``) while keeping the rules the old plain download had - an inode the
agents may rewrite at any moment, a descriptor opened with ``O_NOFOLLOW``, and a
media type taken from the file's own bytes.

And before any of that, the server has to know what the file *is*: the ``moov``
atom of a large ``.mov`` sits at its end, so the probe reads headers and
index tables with ``os.pread`` and never touches the ``mdat``. The movies these
tests probe are built here atom by atom, so each number has a known answer.
"""

import os
import struct
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from schemas.schemas import UploadsPolicy
from tests.conftest import link
from web_chat import media_probe
from web_chat.media_probe import MAX_KEYFRAMES, probe_mp4_fd
from web_chat.media_response import (
    CACHE_NO_STORE,
    CHUNK,
    MEDIA_CSP,
    ByteRange,
    MediaFileResponse,
    RangeNotSatisfiable,
    etag_for,
    parse_range,
    sniff_media_type,
)
from web_chat.uploads import register_upload_routes


# --------------------------------------------------------------------------- #
# MP4/MOV built atom by atom
# --------------------------------------------------------------------------- #


def box(kind: str, payload: bytes) -> bytes:
    """One ISOBMFF box: its size, its type, its payload."""
    return struct.pack(">I", 8 + len(payload)) + kind.encode("latin-1") + payload


def full_header(version: int = 0) -> bytes:
    """The version and flags every "full box" opens with."""
    return bytes([version, 0, 0, 0])


def mvhd(timescale: int, duration: int) -> bytes:
    return box(
        "mvhd",
        full_header()
        + struct.pack(">IIII", 0, 0, timescale, duration)
        + b"\x00" * 80,
    )


def tkhd(width: int, height: int, duration: int) -> bytes:
    return box(
        "tkhd",
        full_header()
        + struct.pack(">IIIII", 0, 0, 1, 0, duration)
        + b"\x00" * 8
        + struct.pack(">hhhh", 0, 0, 0, 0)
        + b"\x00" * 36
        + struct.pack(">II", width << 16, height << 16),
    )


def mdhd(timescale: int, duration: int) -> bytes:
    return box(
        "mdhd",
        full_header()
        + struct.pack(">IIII", 0, 0, timescale, duration)
        + struct.pack(">HH", 0x55C4, 0),
    )


def hdlr(kind: str) -> bytes:
    return box("hdlr", full_header() + struct.pack(">I", 0) + kind.encode() + b"\x00" * 12 + b"\x00")


def stsd(entry: bytes) -> bytes:
    return box("stsd", full_header() + struct.pack(">I", 1) + entry)


def visual_entry(kind: str, width: int, height: int, config: bytes) -> bytes:
    payload = b"\x00" * 6 + struct.pack(">H", 1)  # SampleEntry
    payload += struct.pack(">HHIII", 0, 0, 0, 0, 0)  # VisualSampleEntry, up to the size
    payload += struct.pack(">HH", width, height)
    payload += struct.pack(">II", 0x00480000, 0x00480000)
    payload += struct.pack(">I", 0)
    payload += struct.pack(">H", 1)
    payload += b"\x00" * 32  # compressorname
    payload += struct.pack(">Hh", 0x0018, -1)
    assert len(payload) == 78
    return box(kind, payload + config)


def audio_entry(kind: str, channels: int, rate: int, config: bytes) -> bytes:
    payload = b"\x00" * 6 + struct.pack(">H", 1)  # SampleEntry
    payload += b"\x00" * 8  # version, revision, vendor
    payload += struct.pack(">HHHHI", channels, 16, 0, 0, rate << 16)
    assert len(payload) == 28
    return box(kind, payload + config)


def avcc(profile: int = 0x64, compatibility: int = 0x00, level: int = 0x28) -> bytes:
    return box("avcC", bytes([1, profile, compatibility, level, 0xFF, 0xE1, 0x00, 0x04]) + b"\x67\x64\x00\x28")


def hvcc(
    profile_idc: int = 1,
    tier: int = 0,
    space: int = 0,
    compatibility: int = 0x60000000,
    constraints: bytes = b"\x90\x00\x00\x00\x00\x00",
    level: int = 120,
) -> bytes:
    configuration = bytes([1, (space << 6) | (tier << 5) | profile_idc])
    configuration += struct.pack(">I", compatibility) + constraints + bytes([level])
    return box("hvcC", configuration + b"\x00" * 12)


def esds(object_type: int = 0x40, audio_object_type: int = 2) -> bytes:
    """An AAC-LC configuration, as a track's ``mp4a`` description carries it."""
    specific = bytes([audio_object_type << 3, 0x10])
    decoder_specific = bytes([0x05, len(specific)]) + specific
    decoder_config = (
        bytes([0x04, 13 + len(decoder_specific)])
        + bytes([object_type, 0x15])
        + b"\x00" * 3
        + struct.pack(">II", 128000, 128000)
        + decoder_specific
    )
    descriptor = bytes([0x03, 3 + len(decoder_config)]) + struct.pack(">H", 1) + b"\x00" + decoder_config
    return box("esds", full_header() + descriptor)


def stts(entries) -> bytes:
    body = struct.pack(">I", len(entries))
    for count, delta in entries:
        body += struct.pack(">II", count, delta)
    return box("stts", full_header() + body)


def stss(numbers) -> bytes:
    body = struct.pack(">I", len(numbers))
    return box("stss", full_header() + body + b"".join(struct.pack(">I", number) for number in numbers))


def stsc(entries) -> bytes:
    body = struct.pack(">I", len(entries))
    return box("stsc", full_header() + body + b"".join(struct.pack(">III", *entry) for entry in entries))


def stsz(sizes) -> bytes:
    body = struct.pack(">II", 0, len(sizes))
    return box("stsz", full_header() + body + b"".join(struct.pack(">I", size) for size in sizes))


def stco(offsets) -> bytes:
    body = struct.pack(">I", len(offsets))
    return box("stco", full_header() + body + b"".join(struct.pack(">I", offset) for offset in offsets))


FTYP = box("ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2avc1mp41")


def build_movie(
    *,
    width: int = 1920,
    height: int = 1080,
    video_type: str = "avc1",
    visual_config: bytes = b"",
    sample_sizes=(1000, 2000, 3000, 4000, 5000),
    timescale: int = 60000,
    delta: int = 1001,
    keyframes=(1, 3, 5),
    audio: bool = True,
    movie_timescale: int = 1000,
    movie_duration: int = 2000,
    moov_first: bool = True,
    header: bytes = FTYP,
) -> dict:
    """A whole MP4 in memory, and where its keyframes really start.

    The same movie is built twice: once to measure the ``moov`` (so a chunk
    offset can point past it), once with the offsets that turned out true.
    """
    sizes = list(sample_sizes)
    media_duration = len(sizes) * delta
    numbers = list(range(1, len(sizes) + 1)) if keyframes is None else list(keyframes)
    mdat = box("mdat", b"".join(bytes([0x40 + index % 0xC0]) * size for index, size in enumerate(sizes)))

    def video_trak(chunk_offset: int) -> bytes:
        stbl = box(
            "stbl",
            stsd(
                visual_entry(
                    video_type,
                    width,
                    height,
                    visual_config or (hvcc() if video_type in ("hvc1", "hev1") else avcc()),
                )
            )
            + stts([(len(sizes), delta)])
            + (b"" if keyframes is None else stss(list(keyframes)))
            + stsc([(1, len(sizes), 1)])
            + stsz(sizes)
            + stco([chunk_offset]),
        )
        body = mdhd(timescale, media_duration) + hdlr("vide") + box("minf", stbl)
        return box("trak", tkhd(width, height, media_duration) + box("mdia", body))

    def audio_trak(chunk_offset: int) -> bytes:
        stbl = box(
            "stbl",
            stsd(audio_entry("mp4a", 2, 48000, esds()))
            + stts([(1, 1024)])
            + stsc([(1, 1, 1)])
            + stsz([1024])
            + stco([chunk_offset]),
        )
        body = mdhd(48000, 1024) + hdlr("soun") + box("minf", stbl)
        return box("trak", tkhd(0, 0, 1024) + box("mdia", body))

    def build(chunk_offset: int) -> bytes:
        tracks = video_trak(chunk_offset) + (audio_trak(chunk_offset) if audio else b"")
        return box("moov", mvhd(movie_timescale, movie_duration) + tracks)

    if moov_first:
        draft = build(0)
        chunk_offset = len(header) + len(draft) + 8
        movie = build(chunk_offset)
        assert len(movie) == len(draft)
        data = header + movie + mdat
    else:
        chunk_offset = len(header) + 8
        data = header + mdat + build(chunk_offset)

    positions = []
    running = chunk_offset
    for index, size in enumerate(sizes):
        if index + 1 in numbers:
            positions.append(running)
        running += size
    return {
        "data": data,
        "size": len(data),
        "chunk_offset": chunk_offset,
        "keyframe_numbers": numbers,
        "keyframe_offsets": positions,
        "sizes": sizes,
        "timescale": timescale,
        "delta": delta,
    }


def times(movie: dict) -> list[float]:
    """When each of the movie's keyframes starts, from its own ``stts``."""
    return [
        round((number - 1) * movie["delta"] / movie["timescale"], 3)
        for number in movie["keyframe_numbers"]
    ]


@pytest.fixture
def probe_file(tmp_path):
    """Write a built movie and open it the way a download does."""

    def open_movie(**kwargs):
        movie = build_movie(**kwargs)
        path = tmp_path / f"movie-{abs(hash(movie['data']))}.mp4"
        path.write_bytes(movie["data"])
        fd = os.open(path, os.O_RDONLY)
        try:
            probed = probe_mp4_fd(fd)
        finally:
            os.close(fd)
        return movie, probed

    return open_movie


# --------------------------------------------------------------------------- #
# The probe: what a file is, from its headers alone
# --------------------------------------------------------------------------- #


def test_probe_reports_codecs_size_fps_duration_and_keyframes(probe_file):
    movie, probed = probe_file()
    assert probed["ok"] is True
    assert probed["container"] == "mp4"
    assert probed["size"] == movie["size"]
    assert probed["codec"] == "avc1.640028"
    assert (probed["width"], probed["height"]) == (1920, 1080)
    assert probed["fps"] == 59.94
    assert probed["duration"] == 2.0
    assert probed["bitrate_bps"] == round(movie["size"] * 8 / 2.0)
    assert probed["moov_at_start"] is True
    assert probed["fragmented"] is False
    assert probed["audio_codec"] == "mp4a.40.2"
    assert probed["audio_channels"] == 2
    assert probed["audio_sample_rate"] == 48000
    assert [keyframe["t"] for keyframe in probed["keyframes"]] == times(movie)
    assert [keyframe["offset"] for keyframe in probed["keyframes"]] == movie["keyframe_offsets"]


def test_probe_reports_a_hevc_codec_string(probe_file):
    movie, probed = probe_file(video_type="hvc1")
    assert probed["codec"] == "hvc1.1.6.L120.90"
    assert (probed["width"], probed["height"]) == (1920, 1080)


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"profile_idc": 2, "compatibility": 0x40000000, "level": 93}, "hvc1.2.4.L93.90"),
        ({"tier": 1, "level": 150}, "hvc1.1.6.H150.90"),
        ({"space": 1, "constraints": b"\xb0\x00\x00\x00\x00\x00"}, "hvc1.A1.6.L120.B0"),
        ({"space": 2}, "hvc1.B1.6.L120.90"),
    ],
)
def test_hevc_codec_string_follows_rfc_6381(probe_file, kwargs, expected):
    _movie, probed = probe_file(video_type="hvc1", visual_config=hvcc(**kwargs))
    assert probed["codec"] == expected


@pytest.mark.parametrize(
    "timescale, delta, expected",
    [
        (60000, 1001, 59.94),
        (30000, 1001, 29.97),
        (120000, 1001, 119.88),
        (120, 1, 120.0),
        (60, 1, 60.0),
        (1000, 25, 40.0),
    ],
)
def test_probe_reports_the_exact_frame_rate(probe_file, timescale, delta, expected):
    _movie, probed = probe_file(timescale=timescale, delta=delta)
    assert probed["fps"] == expected


def test_probe_reports_a_moov_at_the_end_without_reading_the_mdat(monkeypatch, tmp_path):
    # 4 MB of samples: a probe that read the file would read them all.
    movie = build_movie(moov_first=False, sample_sizes=(1 << 20,) * 4)
    assert movie["size"] > 4 << 20
    path = tmp_path / "long.mov"
    path.write_bytes(movie["data"])

    real = os.pread
    read = []

    def counting(fd, count, offset):
        block = real(fd, count, offset)
        read.append(len(block))
        return block

    monkeypatch.setattr(media_probe.os, "pread", counting)
    fd = os.open(path, os.O_RDONLY)
    try:
        probed = probe_mp4_fd(fd)
    finally:
        os.close(fd)

    assert probed["moov_at_start"] is False
    assert probed["duration"] == 2.0
    assert probed["codec"] == "avc1.640028"
    assert [keyframe["offset"] for keyframe in probed["keyframes"]] == movie["keyframe_offsets"]
    assert sum(read) < 64 * 1024


def test_probe_names_a_quicktime_container(probe_file):
    quicktime = box("ftyp", b"qt  " + struct.pack(">I", 512) + b"qt  ")
    _movie, probed = probe_file(header=quicktime)
    assert probed["container"] == "quicktime"
    assert probed["brand"] == "qt"


def test_probe_keeps_a_long_film_to_a_few_hundred_keyframes(probe_file):
    sizes = [500] * 5000
    movie, probed = probe_file(sample_sizes=sizes, keyframes=list(range(1, 5001)))
    assert len(probed["keyframes"]) <= MAX_KEYFRAMES
    assert probed["keyframes"][0]["offset"] == movie["keyframe_offsets"][0]
    assert probed["keyframes"][-1]["offset"] == movie["keyframe_offsets"][-1]
    assert probed["keyframes"] == sorted(probed["keyframes"], key=lambda item: item["t"])


def test_a_track_without_a_keyframes_table_starts_at_any_sample(probe_file):
    # No ``stss``: every sample of the track is one a player may start at.
    movie, probed = probe_file(keyframes=None)
    assert [keyframe["t"] for keyframe in probed["keyframes"]] == times(movie)
    assert [keyframe["offset"] for keyframe in probed["keyframes"]] == movie["keyframe_offsets"]
    assert len(probed["keyframes"]) == len(movie["sizes"])


def test_probe_of_a_file_that_is_no_mp4_is_none(tmp_path):
    path = tmp_path / "notes.mp4"
    path.write_bytes(b"<html><body>this is not a movie</body></html>")
    fd = os.open(path, os.O_RDONLY)
    try:
        assert probe_mp4_fd(fd) is None
    finally:
        os.close(fd)


def test_probe_of_an_empty_file_is_none(tmp_path):
    path = tmp_path / "empty.mp4"
    path.write_bytes(b"")
    fd = os.open(path, os.O_RDONLY)
    try:
        assert probe_mp4_fd(fd) is None
    finally:
        os.close(fd)


def test_probe_of_a_movie_cut_inside_its_mdat_still_describes_it(tmp_path):
    # A download in progress: ``moov`` is there, the samples after it are not.
    movie = build_movie()
    path = tmp_path / "partial.mp4"
    path.write_bytes(movie["data"][: movie["chunk_offset"]])
    fd = os.open(path, os.O_RDONLY)
    try:
        probed = probe_mp4_fd(fd)
    finally:
        os.close(fd)
    assert probed["codec"] == "avc1.640028"
    assert probed["fps"] == 59.94
    assert [keyframe["offset"] for keyframe in probed["keyframes"]] == movie["keyframe_offsets"]


def test_probe_of_a_moov_cut_in_half_reports_nothing_rather_than_guessing(tmp_path):
    movie = build_movie()
    path = tmp_path / "cut.mp4"
    path.write_bytes(movie["data"][: len(FTYP) + 64])
    fd = os.open(path, os.O_RDONLY)
    try:
        assert probe_mp4_fd(fd) is None
    finally:
        os.close(fd)


# --------------------------------------------------------------------------- #
# Ranges and ETags
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "header, size, expected",
    [
        ("bytes=0-99", 1000, ByteRange(0, 100)),
        ("bytes=100-", 1000, ByteRange(100, 900)),
        ("bytes=-100", 1000, ByteRange(900, 100)),
        ("bytes=-5000", 1000, ByteRange(0, 1000)),
        ("bytes=0-5000", 1000, ByteRange(0, 1000)),
        ("bytes=999-999", 1000, ByteRange(999, 1)),
        ("bytes=0-0", 1, ByteRange(0, 1)),
        ("BYTES = 5-9", 1000, ByteRange(5, 5)),
    ],
)
def test_a_range_is_read_as_the_spec_says(header, size, expected):
    assert parse_range(header, size) == expected


@pytest.mark.parametrize(
    "header, size",
    [
        (None, 1000),
        ("", 1000),
        ("bytes=", 1000),
        ("bytes=abc", 1000),
        ("bytes=1-2,4-5", 1000),  # several ranges: the whole file is served instead
        ("items=0-1", 1000),  # a unit we do not serve
        ("bytes=5-3", 1000),  # backwards
        ("bytes=--5", 1000),
    ],
)
def test_a_range_we_do_not_serve_means_the_whole_file(header, size):
    assert parse_range(header, size) is None


@pytest.mark.parametrize(
    "header, size",
    [
        ("bytes=1000-", 1000),
        ("bytes=5000-6000", 1000),
        ("bytes=-0", 1000),
        ("bytes=0-", 0),  # an empty file has no byte to give
    ],
)
def test_a_range_outside_the_file_is_unsatisfiable(header, size):
    with pytest.raises(RangeNotSatisfiable):
        parse_range(header, size)


def test_the_etag_names_the_inode_its_size_and_its_mtime(tmp_path):
    first = tmp_path / "a.txt"
    first.write_bytes(b"one")
    other = tmp_path / "b.txt"
    other.write_bytes(b"one")
    info = os.stat(first)
    etag = etag_for(info)
    assert etag.startswith('"') and etag.endswith('"')
    assert etag == f'"{info.st_dev:x}-{info.st_ino:x}-{info.st_size:x}-{info.st_mtime_ns:x}"'
    assert etag != etag_for(os.stat(other))
    first.write_bytes(b"one and a half")
    assert etag != etag_for(os.stat(first))


@pytest.mark.parametrize(
    "head, expected",
    [
        (b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00", "video/mp4"),
        (b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00", "video/quicktime"),
        (b"\x00\x00\x00\x14ftypM4A \x00\x00\x00\x00", "audio/mp4"),
        (b"\x00\x00\x00\x14ftypavif\x00\x00\x00\x00", None),
        (b"RIFF\x00\x00\x00\x00WAVEfmt ", "audio/wav"),
        (b"RIFF\x00\x00\x00\x00AVI LIST", "video/x-msvideo"),
        (b"OggS\x00\x02\x00\x00\x00\x00\x00\x00", "audio/ogg"),
        (b"fLaC\x00\x00\x00\x22", "audio/flac"),
        (b"ID3\x04\x00\x00\x00\x00\x00\x00", "audio/mpeg"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81webm", "video/webm"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81matr", "video/x-matroska"),
        (b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0d", None),
        (b"<!DOCTYPE html><html>", None),
        (b"short", None),
    ],
)
def test_a_media_type_comes_from_the_bytes_not_the_name(head, expected):
    assert sniff_media_type(head) == expected


# --------------------------------------------------------------------------- #
# A workspace file over HTTP
# --------------------------------------------------------------------------- #

PAYLOAD = bytes(range(256)) * 4  # 1024 bytes, every value in it


@pytest.fixture
def files_app(tmp_path):
    """The workspace download routes, on their own."""
    workspaces: dict[str, "os.PathLike"] = {}

    async def space(request: Request):
        user = request.headers.get("x-user")
        if user not in {"alice", "bob"}:
            raise HTTPException(status_code=401)
        workspace = tmp_path / user
        workspace.mkdir(exist_ok=True)
        workspaces[user] = workspace
        return SimpleNamespace(workspace_path=workspace)

    api = APIRouter()
    register_upload_routes(
        api, space, lambda: UploadsPolicy(max_file_mb=1, max_files=3, quota_mb=64)
    )
    app = FastAPI()
    app.include_router(api)
    client = TestClient(app, headers={"x-user": "alice"})
    workspace = tmp_path / "alice"
    workspace.mkdir(exist_ok=True)
    (workspace / "clip.bin").write_bytes(PAYLOAD)
    workspaces["alice"] = workspace
    return client, workspace


def test_a_whole_file_comes_back_as_a_download(files_app):
    client, _ = files_app
    response = client.get("/api/workspace/files/clip.bin")
    assert response.status_code == 200
    assert response.content == PAYLOAD
    assert response.headers["content-length"] == str(len(PAYLOAD))
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == CACHE_NO_STORE
    assert response.headers["etag"].startswith('"')


@pytest.mark.parametrize(
    "header, content_range, body",
    [
        ("bytes=0-9", f"bytes 0-9/{len(PAYLOAD)}", PAYLOAD[:10]),
        ("bytes=10-19", f"bytes 10-19/{len(PAYLOAD)}", PAYLOAD[10:20]),
        ("bytes=1000-", f"bytes 1000-1023/{len(PAYLOAD)}", PAYLOAD[1000:]),
        ("bytes=-8", f"bytes 1016-1023/{len(PAYLOAD)}", PAYLOAD[-8:]),
        ("bytes=0-99999", f"bytes 0-1023/{len(PAYLOAD)}", PAYLOAD),
    ],
)
def test_a_byte_range_comes_back_as_partial_content(files_app, header, content_range, body):
    client, _ = files_app
    response = client.get("/api/workspace/files/clip.bin", headers={"Range": header})
    assert response.status_code == 206
    assert response.content == body
    assert response.headers["content-range"] == content_range
    assert response.headers["content-length"] == str(len(body))
    assert response.headers["accept-ranges"] == "bytes"


def test_an_empty_file_is_an_empty_download_with_no_bytes_to_range(files_app):
    client, workspace = files_app
    (workspace / "empty.txt").write_bytes(b"")
    whole = client.get("/api/workspace/files/empty.txt")
    assert whole.status_code == 200 and whole.content == b""
    assert whole.headers["content-length"] == "0"
    ranged = client.get("/api/workspace/files/empty.txt", headers={"Range": "bytes=0-"})
    assert ranged.status_code == 416
    assert ranged.headers["content-range"] == "bytes */0"


def test_a_file_longer_than_a_block_is_served_whole_and_across_blocks(files_app):
    client, workspace = files_app
    big = bytes(range(256)) * (CHUNK // 256) * 2 + b"last"
    (workspace / "big.bin").write_bytes(big)
    whole = client.get("/api/workspace/files/big.bin")
    assert whole.status_code == 200
    assert whole.headers["content-length"] == str(len(big))
    assert whole.content == big
    straddling = client.get(
        "/api/workspace/files/big.bin",
        headers={"Range": f"bytes={CHUNK - 4}-{CHUNK + 3}"},
    )
    assert straddling.status_code == 206
    assert straddling.content == big[CHUNK - 4 : CHUNK + 4]


def test_a_range_outside_the_file_is_416_and_says_how_long_it_is(files_app):
    client, _ = files_app
    response = client.get("/api/workspace/files/clip.bin", headers={"Range": "bytes=5000-"})
    assert response.status_code == 416
    assert response.headers["content-range"] == f"bytes */{len(PAYLOAD)}"
    assert response.headers["accept-ranges"] == "bytes"
    assert response.content == b""


def test_if_range_of_the_version_the_client_has_resumes_it(files_app):
    client, _ = files_app
    etag = client.get("/api/workspace/files/clip.bin").headers["etag"]
    resumed = client.get(
        "/api/workspace/files/clip.bin", headers={"Range": "bytes=16-31", "If-Range": etag}
    )
    assert resumed.status_code == 206
    assert resumed.content == PAYLOAD[16:32]


def test_if_range_of_another_version_gets_the_whole_file(files_app):
    client, workspace = files_app
    etag = client.get("/api/workspace/files/clip.bin").headers["etag"]
    (workspace / "clip.bin").write_bytes(PAYLOAD + b" - rewritten")
    stale = client.get(
        "/api/workspace/files/clip.bin", headers={"Range": "bytes=16-31", "If-Range": etag}
    )
    assert stale.status_code == 200
    assert stale.content == PAYLOAD + b" - rewritten"
    assert stale.headers["etag"] != etag


def test_head_promises_the_bytes_without_sending_them(files_app):
    client, _ = files_app
    response = client.head("/api/workspace/files/clip.bin")
    assert response.status_code == 200
    assert response.content == b""
    assert response.headers["content-length"] == str(len(PAYLOAD))
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["etag"]
    ranged = client.head("/api/workspace/files/clip.bin", headers={"Range": "bytes=0-9"})
    assert ranged.status_code == 206
    assert ranged.headers["content-range"] == f"bytes 0-9/{len(PAYLOAD)}"
    assert ranged.content == b""


def test_head_of_a_missing_file_is_404(files_app):
    client, _ = files_app
    assert client.head("/api/workspace/files/nothing.bin").status_code == 404


def test_a_file_rewritten_during_the_download_promises_nothing_it_cannot_keep(
    monkeypatch, files_app
):
    # The agents may rewrite a file while the user downloads it: the length the
    # file had when it was opened bounds the body, and a Content-Length (or an
    # ETag) describing those old bytes would be a broken download.
    from web_chat import uploads

    client, workspace = files_app
    (workspace / "live.txt").write_bytes(b"old")
    original = uploads.open_in_workspace

    def changed_after_open(workspace_path, relative):
        opened = original(workspace_path, relative)
        (workspace / relative).write_bytes(b"new and longer")
        return opened

    monkeypatch.setattr(uploads, "open_in_workspace", changed_after_open)
    response = client.get("/api/workspace/files/live.txt")
    assert response.status_code == 200
    assert response.content == b"new"  # the three bytes it promised, no more
    assert "content-length" not in response.headers
    assert "etag" not in response.headers
    assert response.headers["accept-ranges"] == "bytes"


def test_a_link_planted_in_the_workspace_is_never_followed(files_app, tmp_path):
    client, workspace = files_app
    secret = tmp_path / "secret.bin"
    secret.write_bytes(b"secret")
    link(workspace / "link.bin", secret)
    assert client.get("/api/workspace/files/link.bin").status_code == 404
    assert client.head("/api/workspace/files/link.bin").status_code == 404
    assert client.get("/api/workspace/files/clip.bin", headers={"x-user": "bob"}).status_code == 404


def test_a_directory_is_not_a_file(files_app):
    client, workspace = files_app
    (workspace / "folder").mkdir(exist_ok=True)
    assert client.get("/api/workspace/files/folder").status_code == 404


# --------------------------------------------------------------------------- #
# Playable media is served inline, and nothing else is
# --------------------------------------------------------------------------- #


def test_a_video_is_played_inline_under_a_media_csp(files_app):
    client, workspace = files_app
    movie = build_movie(moov_first=False)
    (workspace / "clip.mp4").write_bytes(movie["data"])
    response = client.get("/api/workspace/files/clip.mp4", params={"inline": "1"})
    assert response.status_code == 200
    assert response.content == movie["data"]
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["content-disposition"].startswith("inline;")
    assert response.headers["content-security-policy"] == MEDIA_CSP
    assert response.headers["x-content-type-options"] == "nosniff"
    # And it can be seeked to: the browser asks for the bytes it wants.
    tail = client.get(
        "/api/workspace/files/clip.mp4",
        params={"inline": "1"},
        headers={"Range": "bytes=100-199"},
    )
    assert tail.status_code == 206 and tail.content == movie["data"][100:200]


def test_audio_is_played_inline_too(files_app):
    client, workspace = files_app
    wav = b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt " + b"\x00" * 32
    (workspace / "voice.wav").write_bytes(wav)
    response = client.get("/api/workspace/files/voice.wav", params={"inline": "1"})
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["content-disposition"].startswith("inline;")
    assert response.headers["content-security-policy"] == MEDIA_CSP


def test_a_page_wearing_a_videos_name_stays_an_attachment(files_app):
    client, workspace = files_app
    (workspace / "clip.mp4").write_bytes(b"<!DOCTYPE html><html><script>alert(1)</script>")
    response = client.get("/api/workspace/files/clip.mp4", params={"inline": "1"})
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["content-type"] == "application/octet-stream"
    assert "content-security-policy" not in response.headers


def test_a_video_is_a_plain_download_without_the_inline_flag(files_app):
    client, workspace = files_app
    (workspace / "clip.mp4").write_bytes(build_movie()["data"])
    response = client.get("/api/workspace/files/clip.mp4")
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["content-type"] == "application/octet-stream"
    assert "content-security-policy" not in response.headers


# --------------------------------------------------------------------------- #
# The probe route
# --------------------------------------------------------------------------- #


def test_the_probe_route_describes_a_movie_of_the_workspace(files_app):
    client, workspace = files_app
    movie = build_movie()
    (workspace / "clip.mp4").write_bytes(movie["data"])
    response = client.get("/api/workspace/media-probe/clip.mp4")
    assert response.status_code == 200
    probed = response.json()
    assert probed["codec"] == "avc1.640028"
    assert probed["fps"] == 59.94
    assert (probed["width"], probed["height"]) == (1920, 1080)
    assert [keyframe["offset"] for keyframe in probed["keyframes"]] == movie["keyframe_offsets"]


def test_the_probe_route_refuses_a_file_that_is_no_movie(files_app):
    client, workspace = files_app
    (workspace / "notes.txt").write_bytes(b"just text")
    response = client.get("/api/workspace/media-probe/notes.txt")
    assert response.status_code == 415
    assert "MP4" in response.json()["detail"]


def test_the_probe_route_of_a_missing_file_is_404(files_app):
    client, _ = files_app
    assert client.get("/api/workspace/media-probe/nothing.mp4").status_code == 404


# --------------------------------------------------------------------------- #
# The response class itself
# --------------------------------------------------------------------------- #


@pytest.fixture
def raw_client(tmp_path):
    """A route that hands back a MediaFileResponse over an open descriptor."""
    payload = bytes(range(256)) * (CHUNK // 256) + b"tail"
    target = tmp_path / "blob.bin"
    target.write_bytes(payload)
    opened: list[int] = []
    app = FastAPI()

    @app.get("/raw")
    def raw():
        fd = os.open(target, os.O_RDONLY)
        opened.append(fd)
        return MediaFileResponse(
            fd,
            length=len(payload),
            media_type="application/octet-stream",
            headers={"Content-Length": str(len(payload)), "Accept-Ranges": "bytes"},
        )

    @app.get("/part")
    def part():
        fd = os.open(target, os.O_RDONLY)
        opened.append(fd)
        return MediaFileResponse(
            fd,
            start=10,
            length=6,
            status_code=206,
            media_type="application/octet-stream",
            headers={"Content-Range": f"bytes 10-15/{len(payload)}", "Content-Length": "6"},
        )

    return TestClient(app), payload, opened


def test_the_response_streams_the_whole_file_and_closes_its_descriptor(raw_client):
    client, payload, opened = raw_client
    response = client.get("/raw")
    assert response.status_code == 200
    assert response.content == payload
    assert response.headers["content-length"] == str(len(payload))
    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_the_response_streams_a_range_of_it(raw_client):
    client, payload, opened = raw_client
    response = client.get("/part")
    assert response.status_code == 206
    assert response.content == payload[10:16]
    assert response.headers["content-range"] == f"bytes 10-15/{len(payload)}"
    with pytest.raises(OSError):
        os.fstat(opened[0])


async def test_the_body_is_read_in_one_mebibyte_blocks(tmp_path):
    payload = bytes(range(256)) * (CHUNK // 256) + b"tail"
    target = tmp_path / "big.bin"
    target.write_bytes(payload)
    fd = os.open(target, os.O_RDONLY)
    response = MediaFileResponse(
        fd, length=len(payload), headers={"Content-Length": str(len(payload))}
    )
    blocks = [block async for block in response.blocks()]
    response.close()
    assert [len(block) for block in blocks] == [CHUNK, len(payload) - CHUNK]
    assert b"".join(blocks) == payload
    with pytest.raises(OSError):
        os.fstat(fd)

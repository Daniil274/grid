"""What a video file is, read from its header atoms alone.

A large ``.mov`` may keep its ``moov`` atom - the metadata a player needs to
list the codecs, the size of the picture, the duration and the keyframes it can
seek to - at the very *end*: a writer appends the movie first and writes the
index last. Reading the file to find it would pull the whole ``mdat`` through
the server's memory.

So this module walks the atom tree with ``os.pread`` and never reads a byte it
does not need: a box header here (16 bytes), a ``moov`` child's fields there,
and the index tables (``stts``, ``stsz``, ``stco``) in one contiguous read each.
A multi-gigabyte file costs a few megabytes at most.

The result is what a player and a chat need to stream a file:

    {"ok": True, "container": "mp4", "codec": "avc1.640028",
     "width": 1920, "height": 1080, "fps": 59.94, "duration": 12.345,
     "size": 12345678, "bitrate_bps": 8000000, "moov_at_start": False,
     "audio_codec": "mp4a.40.2", "audio_channels": 2,
     "audio_sample_rate": 48000, "fragmented": False,
     "keyframes": [{"t": 0.0, "offset": 40}, {"t": 2.002, "offset": 220000}]}

Only what the file itself says is reported: a format we do not parse (a
fragment's samples, a codec we know nothing about) is named as far as it was
read, never guessed. A file that is not an MP4/MOV at all is ``None``.
"""

from __future__ import annotations

import bisect
import os
import struct
import sys
from array import array
from dataclasses import dataclass, field
from typing import Iterator, Optional

#: Most keyframes reported: a player needs enough of them to seek, and a chat's
#: JSON should stay one sentence long - a 3 hour film has tens of thousands.
MAX_KEYFRAMES = 2000

#: Largest index table read in one piece (``stsz``/``stco``/``stts``/``stsc``).
#: A bigger one is left alone: the file is described without its details.
MAX_TABLE_BYTES = 48 << 20

#: Most sample sizes worth reading (4 bytes each) to place keyframe offsets.
MAX_SAMPLES = 4_000_000

#: Top-level box types an ISOBMFF file may open with; anything else is a file
#: this parser has nothing to say about.
_TOP_LEVEL = frozenset(
    {
        b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"pnot", b"uuid",
        b"styp", b"meta", b"pdin", b"mfra", b"moof", b"sidx", b"prft",
    }
)

#: Sample entry formats that describe a picture, and ones that describe sound.
VISUAL = frozenset({"avc1", "avc3", "hvc1", "hev1", "vp08", "vp09", "av01", "mp4v", "s263", "dvh1", "dvhe"})
AUDIO = frozenset({"mp4a", "ac-3", "ec-3", "Opus", "fLaC", "alac", "sowt", "twos", "lpcm", "mp3 "})

_BOX_HEADER = struct.Struct(">I4s")
_LARGE_SIZE = struct.Struct(">Q")
_U32 = struct.Struct(">I")
_U16 = struct.Struct(">H")


@dataclass(frozen=True)
class Box:
    """One parsed box: its type and the bounds of its payload (header excluded)."""

    type: str
    start: int
    end: int

    @property
    def size(self) -> int:
        return self.end - self.start


class Reader:
    """The boxes and table bytes of one open file, read where they lie.

    ``pread`` never moves the descriptor's own offset and reads exactly the
    asked-for bytes, so a probe of a file someone else is streaming costs
    nothing to them.
    """

    def __init__(self, fd: int, size: int) -> None:
        self.fd = fd
        self.size = size

    def read(self, offset: int, count: int) -> bytes:
        """Up to *count* bytes at *offset*; shorter only at the end of the file."""
        if count <= 0 or offset < 0 or offset >= self.size:
            return b""
        count = min(count, self.size - offset)
        blocks: list[bytes] = []
        while count > 0:
            try:
                block = os.pread(self.fd, count, offset)
            except OSError:
                break
            if not block:
                break
            blocks.append(block)
            offset += len(block)
            count -= len(block)
        if not blocks:
            return b""
        return blocks[0] if len(blocks) == 1 else b"".join(blocks)

    def boxes(self, start: int, end: int) -> Iterator[Box]:
        """The boxes laid out one after another in ``[start, end)``."""
        offset = start
        while offset + 8 <= end:
            head = self.read(offset, 16)
            if len(head) < 8:
                return
            size, kind = _BOX_HEADER.unpack_from(head)
            header = 8
            if size == 1:
                if len(head) < 16:
                    return
                size = _LARGE_SIZE.unpack_from(head, 8)[0]
                header = 16
            elif size == 0:  # runs to the end of its parent
                size = end - offset
            if size < header or offset + size > end:  # a truncated or damaged file
                return
            yield Box(kind.decode("latin-1"), offset + header, offset + size)
            offset += size


def _child(reader: Reader, parent: Box, kind: str) -> Optional[Box]:
    for box in reader.boxes(parent.start, parent.end):
        if box.type == kind:
            return box
    return None


def _children(reader: Reader, parent: Box, kind: str) -> list[Box]:
    return [box for box in reader.boxes(parent.start, parent.end) if box.type == kind]


def _child_from(reader: Reader, parent: Box, skip: int, kind: str) -> Optional[Box]:
    """Box *kind* among the children of a sample entry, which start *skip* bytes in."""
    for box in reader.boxes(parent.start + skip, parent.end):
        if box.type == kind:
            return box
    return None


def _timescale_duration(data: bytes) -> tuple[int, int]:
    """``(timescale, duration)`` of an ``mvhd`` or ``mdhd`` payload - same fields."""
    if len(data) < 20:
        return 0, 0
    if data[0] == 1:
        if len(data) < 32:
            return 0, 0
        return _U32.unpack_from(data, 20)[0], _LARGE_SIZE.unpack_from(data, 24)[0]
    return _U32.unpack_from(data, 12)[0], _U32.unpack_from(data, 16)[0]


def _layout(reader: Reader) -> Optional[tuple[Box, bool, str]]:
    """``(moov, moov_at_start, brand)`` of an ISOBMFF file, or None.

    Only the top-level box headers are stepped over: nothing of ``mdat`` is read
    even when ``moov`` lies beyond it.
    """
    moov: Optional[Box] = None
    moov_at_start = True
    brand = ""
    seen_media = False
    first = True
    for box in reader.boxes(0, reader.size):
        if first:
            if box.type.encode("latin-1", "replace") not in _TOP_LEVEL:
                return None
            first = False
        if box.type == "ftyp":
            if not brand:
                brand = reader.read(box.start, 4).decode("latin-1", "replace")
        elif box.type in ("mdat", "moof"):
            seen_media = True
        elif box.type == "moov" and moov is None:
            moov = box
            moov_at_start = not seen_media
        if moov is not None and brand:
            break
    if moov is None or first:
        return None
    return moov, moov_at_start, brand


def _sample_entry(reader: Reader, stsd: Box) -> Optional[Box]:
    """The first description of ``stsd`` (its entries start after version and count)."""
    for entry in reader.boxes(stsd.start + 8, stsd.end):
        return entry
    return None


def _hevc_codec(kind: str, data: bytes) -> str:
    """RFC 6381 for an HEVC sample entry: ``hvc1.1.6.L120.90``."""
    if len(data) < 13:
        return kind
    profile_space = data[1] >> 6
    tier = (data[1] >> 5) & 1
    profile = data[1] & 0x1F
    compatibility = _U32.unpack_from(data, 2)[0]
    bits = f"{compatibility:X}".rstrip("0") or "0"
    constraints = [f"{byte:02X}" for byte in data[6:12]]
    while constraints and constraints[-1] == "00":
        constraints.pop()
    prefix = "" if profile_space == 0 else chr(ord("A") + profile_space - 1)
    parts = [kind, f"{prefix}{profile}", bits, f"{'H' if tier else 'L'}{data[12]}", *constraints]
    return ".".join(parts)


def _visual_codec(reader: Reader, entry: Box) -> str:
    kind = entry.type
    if kind in ("avc1", "avc3"):
        config = _child_from(reader, entry, 78, "avcC")
        if config is not None:
            head = reader.read(config.start, 4)
            if len(head) >= 4:
                return f"{kind}.{head[1]:02X}{head[2]:02X}{head[3]:02X}"
        return kind
    if kind in ("hvc1", "hev1"):
        config = _child_from(reader, entry, 78, "hvcC")
        if config is not None:
            return _hevc_codec(kind, reader.read(config.start, 13))
        return kind
    if kind in ("vp08", "vp09"):
        config = _child_from(reader, entry, 78, "vpcC")
        if config is not None:
            data = reader.read(config.start, 7)
            if len(data) >= 7 and data[0] >= 1:
                return f"{kind}.{data[4]:02d}.{data[5]:02d}.{data[6] >> 4:02d}"
        return kind
    if kind == "av01":
        config = _child_from(reader, entry, 78, "av1C")
        if config is not None:
            data = reader.read(config.start, 4)
            if len(data) >= 4:
                profile = data[1] >> 5
                level = data[1] & 0x1F
                tier = "H" if data[2] & 0x80 else "M"
                depth = 12 if data[2] & 0x40 else (10 if data[2] & 0x20 else 8)
                return f"av01.{profile}.{level:02d}{tier}.{depth:02d}"
        return kind
    return kind


def _descriptors(data: bytes, offset: int, end: int) -> Iterator[tuple[int, int, int]]:
    """MPEG-4 descriptors at *offset*: ``(tag, payload start, payload end)``."""
    end = min(end, len(data))
    while offset < end:
        tag = data[offset]
        offset += 1
        length = 0
        for _ in range(4):
            if offset >= end:
                return
            byte = data[offset]
            offset += 1
            length = (length << 7) | (byte & 0x7F)
            if not byte & 0x80:
                break
        stop = min(offset + length, end)
        yield tag, offset, stop
        offset = stop


def _esds_codec(data: bytes) -> tuple[int, int]:
    """``(objectTypeIndication, audioObjectType)`` of an ``esds`` payload."""
    oti = 0
    aot = 0
    for tag, start, end in _descriptors(data, 4, len(data)):  # after version and flags
        if tag != 0x03 or start + 3 > end:  # not an ES_Descriptor
            continue
        flags = data[start + 2]
        offset = start + 3
        if flags & 0x80:  # dependsOn_ES_ID
            offset += 2
        if flags & 0x40 and offset < end:  # URL string
            offset += 1 + data[offset]
        if flags & 0x20:  # OCR_ES_Id
            offset += 2
        for nested, nested_start, nested_end in _descriptors(data, offset, end):
            if nested != 0x04 or nested_start >= nested_end:  # not a DecoderConfigDescriptor
                continue
            oti = data[nested_start]
            for config, config_start, config_end in _descriptors(data, nested_start + 13, nested_end):
                if config == 0x05 and config_start < config_end:  # AudioSpecificConfig
                    aot = data[config_start] >> 3
                    if aot == 31 and config_start + 1 < config_end:
                        aot = 32 + (((data[config_start] & 0x07) << 3) | (data[config_start + 1] >> 5))
    return oti, aot


def _audio_codec(reader: Reader, entry: Box) -> str:
    if entry.type != "mp4a":
        return entry.type
    config = _child_from(reader, entry, 28, "esds")
    if config is None:
        return entry.type
    oti, aot = _esds_codec(reader.read(config.start, min(config.size, 4096)))
    if oti == 0x40 and aot:
        return f"mp4a.40.{aot}"  # AAC, as RFC 6381 spells it: mp4a.40.2 is AAC-LC
    if oti:
        return f"mp4a.{oti:02X}"
    return entry.type


def _visual(reader: Reader, entry: Box) -> dict:
    """Size, format and codec string of a visual sample entry."""
    head = reader.read(entry.start, 78)
    track = {"format": entry.type, "codec": _visual_codec(reader, entry), "width": 0, "height": 0}
    if len(head) >= 28:
        track["width"] = _U16.unpack_from(head, 24)[0]
        track["height"] = _U16.unpack_from(head, 26)[0]
    return track


def _audio(reader: Reader, entry: Box) -> dict:
    """Channels, sample rate and codec string of an audio sample entry."""
    head = reader.read(entry.start, 28)
    track = {
        "format": entry.type,
        "codec": _audio_codec(reader, entry),
        "audio_channels": 0,
        "audio_sample_rate": 0,
    }
    if len(head) >= 28:
        track["audio_channels"] = _U16.unpack_from(head, 16)[0]
        track["audio_sample_rate"] = _U32.unpack_from(head, 24)[0] >> 16
    return track


@dataclass
class Timeline:
    """The decoding timeline of a track - its ``stts`` runs.

    ``runs`` are ``(first sample, samples, units at its start, units per sample)``
    indexed from zero, so the time of any sample is one lookup away.
    """

    runs: list[tuple[int, int, int, int]] = field(default_factory=list)
    starts: list[int] = field(default_factory=list)
    samples: int = 0
    units: int = 0

    def time_of(self, index: int, timescale: int) -> Optional[float]:
        if not self.runs or timescale <= 0 or index < 0 or index >= self.samples:
            return None
        position = bisect.bisect_right(self.starts, index) - 1
        first, _count, start, delta = self.runs[position]
        return (start + (index - first) * delta) / timescale


def _timeline(reader: Reader, box: Box) -> Timeline:
    """The sample timeline of a ``stts`` box."""
    head = reader.read(box.start, 8)
    if len(head) < 8:
        return Timeline()
    count = _U32.unpack_from(head, 4)[0]
    if count <= 0 or count * 8 > MAX_TABLE_BYTES:
        return Timeline()
    data = reader.read(box.start + 8, count * 8)
    if len(data) < count * 8:
        return Timeline()
    timeline = Timeline()
    sample = 0
    units = 0
    for index in range(count):
        size, delta = struct.unpack_from(">II", data, index * 8)
        if not size:
            continue
        timeline.runs.append((sample, size, units, delta))
        timeline.starts.append(sample)
        sample += size
        units += size * delta
    timeline.samples = sample
    timeline.units = units
    return timeline


def _sample_sizes(reader: Reader, box: Box) -> tuple[int, Optional[array], int]:
    """``(count, sizes, default)``: the sizes table, or one size every sample has."""
    head = reader.read(box.start, 12)
    if len(head) < 12:
        return 0, None, 0
    default = _U32.unpack_from(head, 4)[0]
    count = _U32.unpack_from(head, 8)[0]
    if default or not count:
        return count, None, default
    if count > MAX_SAMPLES or count * 4 > MAX_TABLE_BYTES:
        return count, None, 0
    data = reader.read(box.start + 12, count * 4)
    if len(data) < count * 4:
        return count, None, 0
    sizes = array("I", data)
    if sys.byteorder == "little":
        sizes.byteswap()
    return count, sizes, 0


def _chunk_offsets(reader: Reader, box: Box) -> array:
    """The file offsets of a track's chunks, from ``stco`` or ``co64``."""
    head = reader.read(box.start, 8)
    if len(head) < 8:
        return array("Q")
    count = _U32.unpack_from(head, 4)[0]
    width = 8 if box.type == "co64" else 4
    if count <= 0 or count * width > MAX_TABLE_BYTES:
        return array("Q")
    data = reader.read(box.start + 8, count * width)
    if len(data) < count * width:
        return array("Q")
    offsets = array("Q" if width == 8 else "I", data)
    if sys.byteorder == "little":
        offsets.byteswap()
    return offsets


def _chunk_runs(reader: Reader, box: Box, chunks: int) -> list[tuple[int, int, int, int]]:
    """``stsc`` as ``(first chunk, chunks, samples per chunk, first sample)`` runs."""
    head = reader.read(box.start, 8)
    if len(head) < 8:
        return []
    count = _U32.unpack_from(head, 4)[0]
    if count <= 0 or count * 12 > MAX_TABLE_BYTES:
        return []
    data = reader.read(box.start + 8, count * 12)
    if len(data) < count * 12:
        return []
    entries = [struct.unpack_from(">III", data, index * 12) for index in range(count)]
    runs: list[tuple[int, int, int, int]] = []
    sample = 0
    for index, (first_chunk, per_chunk, _description) in enumerate(entries):
        if per_chunk <= 0:
            continue
        last = entries[index + 1][0] - 1 if index + 1 < len(entries) else chunks
        span = min(last, chunks) - (first_chunk - 1)
        if span <= 0:
            continue
        runs.append((first_chunk - 1, span, per_chunk, sample))
        sample += span * per_chunk
    return runs


def _sync_samples(reader: Reader, box: Optional[Box], samples: int) -> Optional[list[int]]:
    """The 1-based numbers of the samples a player may start at; None when all are."""
    if box is None:
        return None
    head = reader.read(box.start, 8)
    if len(head) < 8:
        return None
    count = _U32.unpack_from(head, 4)[0]
    if count <= 0 or count * 4 > MAX_TABLE_BYTES:
        return None
    data = reader.read(box.start + 8, count * 4)
    if len(data) < count * 4:
        return None
    numbers = array("I", data)
    if sys.byteorder == "little":
        numbers.byteswap()
    return [number for number in numbers if 0 < number <= samples]


def _evenly(numbers: list[int], limit: int) -> list[int]:
    """At most *limit* of *numbers*, spread over the whole list, ends included."""
    if len(numbers) <= limit:
        return numbers
    step = (len(numbers) - 1) / (limit - 1)
    return [numbers[round(index * step)] for index in range(limit)]


def _sample_offset(
    index: int,
    runs: list[tuple[int, int, int, int]],
    offsets: array,
    sizes: Optional[array],
    default: int,
) -> Optional[int]:
    """Where sample *index* starts in the file, from its chunk and its size."""
    if sizes is not None and index >= len(sizes):
        return None
    for first_chunk, chunks, per_chunk, first_sample in runs:
        if index >= first_sample + chunks * per_chunk:
            continue
        within = index - first_sample
        chunk = first_chunk + within // per_chunk
        if chunk >= len(offsets):
            return None
        start = first_sample + (within // per_chunk) * per_chunk
        offset = int(offsets[chunk])
        for sample in range(start, index):
            offset += int(sizes[sample]) if sizes is not None else default
        return offset
    return None


def _keyframes(reader: Reader, track: dict) -> list[dict]:
    """``[{"t": seconds, "offset": bytes}]`` of the keyframes of *track*."""
    stbl = track.get("stbl")
    timescale = track.get("timescale") or 0
    if stbl is None or timescale <= 0:
        return []
    stts = _child(reader, stbl, "stts")
    stsc = _child(reader, stbl, "stsc")
    stsz = _child(reader, stbl, "stsz")
    stco = _child(reader, stbl, "stco") or _child(reader, stbl, "co64")
    if stts is None or stsc is None or stsz is None or stco is None:
        return []
    timeline = _timeline(reader, stts)
    if not timeline.samples:
        return []
    _count, sizes, default = _sample_sizes(reader, stsz)
    if sizes is None and not default:
        return []
    offsets = _chunk_offsets(reader, stco)
    if not len(offsets):
        return []
    runs = _chunk_runs(reader, stsc, len(offsets))
    if not runs:
        return []
    sync = _sync_samples(reader, _child(reader, stbl, "stss"), timeline.samples)
    if sync is None:  # every sample can be started at
        if timeline.samples <= MAX_KEYFRAMES:
            numbers = list(range(1, timeline.samples + 1))
        else:
            step = timeline.samples / MAX_KEYFRAMES
            numbers = sorted({min(timeline.samples, 1 + int(index * step)) for index in range(MAX_KEYFRAMES)})
    else:
        numbers = _evenly(sync, MAX_KEYFRAMES)
    keyframes: list[dict] = []
    for number in numbers:
        index = number - 1
        offset = _sample_offset(index, runs, offsets, sizes, default)
        position = timeline.time_of(index, timescale)
        if offset is None or position is None:
            continue
        keyframes.append({"t": round(position, 3), "offset": offset})
    return keyframes


def _track(reader: Reader, trak: Box) -> Optional[dict]:
    """What one ``trak`` says about its media."""
    mdia = _child(reader, trak, "mdia")
    if mdia is None:
        return None
    track: dict = {"handler": "", "timescale": 0, "duration": 0.0, "format": "", "codec": None, "stbl": None}
    hdlr = _child(reader, mdia, "hdlr")
    if hdlr is not None:
        track["handler"] = reader.read(hdlr.start + 8, 4).decode("latin-1", "replace")
    mdhd = _child(reader, mdia, "mdhd")
    if mdhd is not None:
        timescale, units = _timescale_duration(reader.read(mdhd.start, min(mdhd.size, 32)))
        track["timescale"] = timescale
        track["duration"] = units / timescale if timescale else 0.0
    minf = _child(reader, mdia, "minf")
    stbl = _child(reader, minf, "stbl") if minf is not None else None
    track["stbl"] = stbl
    if stbl is not None:
        stsd = _child(reader, stbl, "stsd")
        entry = _sample_entry(reader, stsd) if stsd is not None else None
        if entry is not None:
            if entry.type in VISUAL or (entry.type not in AUDIO and track["handler"] == "vide"):
                track.update(_visual(reader, entry))
            else:
                track.update(_audio(reader, entry))
    return track


def _fps(reader: Reader, track: dict) -> Optional[float]:
    """Frames a second, from the media timeline: 60000/1001 is 59.94, exactly."""
    stbl = track.get("stbl")
    timescale = track.get("timescale") or 0
    if stbl is None or timescale <= 0:
        return None
    stts = _child(reader, stbl, "stts")
    if stts is None:
        return None
    timeline = _timeline(reader, stts)
    if not timeline.samples or not timeline.units:
        return None
    return round(timeline.samples * timescale / timeline.units, 3)


def probe_mp4_fd(fd: int, size: Optional[int] = None) -> Optional[dict]:
    """What the MP4/MOV file *fd* is, or None when it is no such file.

    Only box headers and the ``moov``'s own tables are read, wherever the atom
    lies: a file whose ``moov`` is at the end (or one still being written) is
    described as cheaply as one that keeps it first. The descriptor stays open -
    the caller owns it.
    """
    total = os.fstat(fd).st_size if size is None else size
    if total <= 0:
        return None
    reader = Reader(fd, total)
    layout = _layout(reader)
    if layout is None:
        return None
    moov, moov_at_start, brand = layout

    timescale = 0
    units = 0
    movie = _child(reader, moov, "mvhd")
    if movie is not None:
        timescale, units = _timescale_duration(reader.read(movie.start, min(movie.size, 32)))
    tracks = [track for track in (_track(reader, trak) for trak in _children(reader, moov, "trak")) if track]
    video = next((track for track in tracks if track["handler"] == "vide"), None) or next(
        (track for track in tracks if track["format"] in VISUAL), None
    )
    audio = next((track for track in tracks if track["handler"] == "soun"), None) or next(
        (track for track in tracks if track["format"] in AUDIO), None
    )
    duration = units / timescale if timescale and units else 0.0
    if not duration:
        duration = max((track["duration"] for track in tracks), default=0.0)
    duration = round(duration, 3)

    result: dict = {
        "ok": True,
        "container": "quicktime" if brand.startswith("qt") else "mp4",
        "brand": brand.strip(),
        "size": total,
        "duration": duration,
        "bitrate_bps": round(total * 8 / duration) if duration else 0,
        "moov_at_start": moov_at_start,
        "fragmented": _child(reader, moov, "mvex") is not None,
        "codec": None,
        "width": 0,
        "height": 0,
        "fps": None,
        "keyframes": [],
        "audio_codec": None,
        "audio_channels": 0,
        "audio_sample_rate": 0,
    }
    if video is not None:
        result["codec"] = video.get("codec")
        result["width"] = video.get("width", 0)
        result["height"] = video.get("height", 0)
        result["fps"] = _fps(reader, video)
        if not result["fragmented"]:
            result["keyframes"] = _keyframes(reader, video)
    if audio is not None:
        result["audio_codec"] = audio.get("codec")
        result["audio_channels"] = audio.get("audio_channels", 0)
        result["audio_sample_rate"] = audio.get("audio_sample_rate", 0)
    return result

from __future__ import annotations

import os
import stat
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Mapping, Sequence, Tuple, Union

import zstandard

from .fm_save import (
    FMF_PREFIX,
    MAX_INDEX_SIZE,
    PRIMARY_HEADER_SIZE,
    ArchiveEntry,
    FMSaveArchive,
    FMSaveError,
    InvalidFMSaveError,
)


class FMFWriteError(FMSaveError):
    """FMF archive could not be rebuilt safely."""


@dataclass(frozen=True)
class FMFRepackResult:
    output_path: Path
    replaced_entries: Tuple[str, ...]


@dataclass(frozen=True)
class _IndexEntryTemplate:
    stem: str
    suffix: str
    path: str


@dataclass(frozen=True)
class _IndexGroupTemplate:
    directory: str
    entries: Tuple[_IndexEntryTemplate, ...]


@dataclass(frozen=True)
class _IndexTemplate:
    title: str
    root_entries: Tuple[_IndexEntryTemplate, ...]
    directory_groups: Tuple[_IndexGroupTemplate, ...]
    trailer: bytes


class _IndexCursor:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.position = 0

    def read(self, size: int) -> bytes:
        if size < 0 or self.position + size > len(self.data):
            raise FMFWriteError("FMF index ended unexpectedly while rebuilding it.")
        value = self.data[self.position : self.position + size]
        self.position += size
        return value

    def uint32(self) -> int:
        return struct.unpack("<I", self.read(4))[0]

    def uint64(self) -> int:
        return struct.unpack("<Q", self.read(8))[0]

    def int64(self) -> int:
        return struct.unpack("<q", self.read(8))[0]

    def text(self) -> str:
        size = self.uint32()
        try:
            return self.read(size).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FMFWriteError("FMF index contains invalid UTF-8 text.") from exc


def _read_index_template(archive: FMSaveArchive) -> _IndexTemplate:
    index_data_offset = archive.header.index_offset + len(FMF_PREFIX)
    compressed_size = archive.header.file_size - index_data_offset
    try:
        with archive.path.open("rb") as handle:
            handle.seek(archive.container_offset + index_data_offset)
            compressed = handle.read(compressed_size)
        if len(compressed) != compressed_size:
            raise FMFWriteError("FMF index payload is truncated.")
        data = zstandard.ZstdDecompressor().decompress(
            compressed, max_output_size=MAX_INDEX_SIZE
        )
    except OSError as exc:
        raise FMFWriteError("Could not read the original FMF index.") from exc
    except zstandard.ZstdError as exc:
        raise FMFWriteError("Could not decompress the original FMF index.") from exc

    cursor = _IndexCursor(data)
    title = cursor.text()
    parsed_entries: List[Tuple[str, _IndexEntryTemplate, Tuple[int, ...]]] = []

    def read_group(directory: str) -> Tuple[_IndexEntryTemplate, ...]:
        count = cursor.uint32()
        if count > 10_000_000:
            raise FMFWriteError("FMF index entry count is unreasonable.")
        result: List[_IndexEntryTemplate] = []
        for _ in range(count):
            stem = cursor.text()
            suffix = cursor.text()
            path = "{}/{}{}".format(directory, stem, suffix) if directory else stem + suffix
            numeric = (
                cursor.uint64(),
                cursor.uint64(),
                cursor.uint64(),
                cursor.int64(),
                cursor.int64(),
            )
            template = _IndexEntryTemplate(stem=stem, suffix=suffix, path=path)
            parsed_entries.append((directory, template, numeric))
            result.append(template)
        return tuple(result)

    root_entries = read_group("")
    directory_count = cursor.uint32()
    if directory_count > 100_000:
        raise FMFWriteError("FMF index directory count is unreasonable.")
    groups: List[_IndexGroupTemplate] = []
    for _ in range(directory_count):
        directory = cursor.text()
        groups.append(
            _IndexGroupTemplate(directory=directory, entries=read_group(directory))
        )

    if title != archive.archive_title or len(parsed_entries) != len(archive.entries):
        raise FMFWriteError("The validated archive and its raw index do not agree.")
    for parsed, entry in zip(parsed_entries, archive.entries):
        directory, template, numeric = parsed
        expected_numeric = (
            entry.compressed_offset,
            entry.compressed_size,
            entry.uncompressed_size,
            entry.timestamp_created,
            entry.timestamp_modified,
        )
        if (
            directory != entry.directory
            or template.path != entry.path
            or numeric != expected_numeric
        ):
            raise FMFWriteError("The validated archive and its raw entries do not agree.")

    return _IndexTemplate(
        title=title,
        root_entries=root_entries,
        directory_groups=tuple(groups),
        trailer=data[cursor.position :],
    )


def _encoded_text(value: str) -> bytes:
    raw = value.encode("utf-8")
    return struct.pack("<I", len(raw)) + raw


def _build_index(
    template: _IndexTemplate, updated_entries: Mapping[str, ArchiveEntry]
) -> bytes:
    result = bytearray(_encoded_text(template.title))

    def append_group(entries: Sequence[_IndexEntryTemplate]) -> None:
        result.extend(struct.pack("<I", len(entries)))
        for item in entries:
            entry = updated_entries[item.path]
            result.extend(_encoded_text(item.stem))
            result.extend(_encoded_text(item.suffix))
            result.extend(
                struct.pack(
                    "<QQQqq",
                    entry.compressed_offset,
                    entry.compressed_size,
                    entry.uncompressed_size,
                    entry.timestamp_created,
                    entry.timestamp_modified,
                )
            )

    append_group(template.root_entries)
    result.extend(struct.pack("<I", len(template.directory_groups)))
    for group in template.directory_groups:
        result.extend(_encoded_text(group.directory))
        append_group(group.entries)
    result.extend(template.trailer)
    if len(result) > MAX_INDEX_SIZE:
        raise FMFWriteError("Rebuilt FMF index exceeds the supported size limit.")
    return bytes(result)


def _copy_exact(source, destination, size: int, chunk_size: int) -> None:
    remaining = size
    while remaining:
        chunk = source.read(min(remaining, chunk_size))
        if not chunk:
            raise FMFWriteError("An original compressed entry payload is truncated.")
        destination.write(chunk)
        remaining -= len(chunk)


def _write_replacement(
    destination,
    value: Union[bytes, bytearray, memoryview],
    compressor: zstandard.ZstdCompressor,
    chunk_size: int,
) -> None:
    try:
        view = memoryview(value).cast("B")
    except (TypeError, ValueError) as exc:
        raise TypeError("FMF replacement values must be contiguous bytes-like objects.") from exc
    with compressor.stream_writer(
        destination, size=view.nbytes, closefd=False
    ) as writer:
        for position in range(0, view.nbytes, chunk_size):
            writer.write(view[position : position + chunk_size])


def _lexical_absolute(path: Union[str, os.PathLike[str]]) -> Path:
    return Path(os.path.abspath(os.fspath(Path(path).expanduser())))


def _is_same_file(source: Path, destination: Path) -> bool:
    try:
        return os.path.samefile(source, destination)
    except (FileNotFoundError, OSError):
        return destination.resolve(strict=False) == source.resolve(strict=True)


def repack_fmf_archive(
    source_path: Union[str, os.PathLike[str]],
    output_path: Union[str, os.PathLike[str]],
    replacements: Mapping[str, Union[bytes, bytearray, memoryview]],
    *,
    compression_level: int = 6,
    chunk_size: int = 1024 * 1024,
) -> FMFRepackResult:
    """Rebuild an FMF archive while replacing selected uncompressed entries.

    Replacement keys may be full archive paths or unambiguous basenames. Unchanged
    entries retain their original zstd frames byte-for-byte. The source is never
    overwritten, and the completed output is published atomically.
    """

    if chunk_size <= 0:
        raise ValueError("chunk_size must be greater than zero.")
    source = Path(source_path).expanduser().resolve(strict=True)
    destination = _lexical_absolute(output_path)
    if _is_same_file(source, destination):
        raise ValueError("The original FMF archive cannot be overwritten.")
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("Output FMF archive already exists: {}".format(destination))

    archive = FMSaveArchive(source)
    template = _read_index_template(archive)
    resolved_replacements: Dict[str, Union[bytes, bytearray, memoryview]] = {}
    for requested_name, value in replacements.items():
        if not isinstance(requested_name, str):
            raise TypeError("FMF replacement entry names must be strings.")
        if not isinstance(value, (bytes, bytearray, memoryview)):
            raise TypeError("FMF replacement values must be bytes-like objects.")
        entry = archive.get_entry(requested_name)
        if entry.path in resolved_replacements:
            raise ValueError("The same FMF entry was replaced more than once: {}".format(entry.path))
        resolved_replacements[entry.path] = value

    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".{}.".format(destination.name), suffix=".tmp", dir=str(destination.parent)
    )
    temporary_path = Path(temporary_name)
    published = False
    descriptor_open = True
    try:
        mode = stat.S_IMODE(source.stat().st_mode)
        os.fchmod(descriptor, mode)
        compressor = zstandard.ZstdCompressor(
            level=compression_level, write_checksum=True, write_content_size=True
        )
        updated_entries: Dict[str, ArchiveEntry] = {}
        output_stream = os.fdopen(descriptor, "w+b")
        descriptor_open = False
        with output_stream as output, source.open("rb") as original:
            output.write(b"\x00" * PRIMARY_HEADER_SIZE)
            for entry in sorted(archive.entries, key=lambda item: item.compressed_offset):
                new_offset = output.tell() - PRIMARY_HEADER_SIZE
                start = output.tell()
                replacement = resolved_replacements.get(entry.path)
                if replacement is None:
                    original.seek(PRIMARY_HEADER_SIZE + entry.compressed_offset)
                    _copy_exact(original, output, entry.compressed_size, chunk_size)
                    uncompressed_size = entry.uncompressed_size
                else:
                    _write_replacement(output, replacement, compressor, chunk_size)
                    uncompressed_size = memoryview(replacement).nbytes
                compressed_size = output.tell() - start
                updated_entries[entry.path] = ArchiveEntry(
                    name=entry.name,
                    directory=entry.directory,
                    compressed_offset=new_offset,
                    compressed_size=compressed_size,
                    uncompressed_size=uncompressed_size,
                    timestamp_created=entry.timestamp_created,
                    timestamp_modified=entry.timestamp_modified,
                )

            index_offset = output.tell()
            index = _build_index(template, updated_entries)
            output.write(FMF_PREFIX)
            output.write(compressor.compress(index))
            output.seek(0)
            output.write(
                FMF_PREFIX
                + struct.pack(
                    "<QQB",
                    index_offset - len(FMF_PREFIX),
                    archive.header.metadata,
                    archive.header.flags,
                )
            )
            output.flush()
            os.fsync(output.fileno())

        try:
            os.link(temporary_path, destination)
        except FileExistsError as exc:
            raise FileExistsError(
                "Output FMF archive already exists: {}".format(destination)
            ) from exc
        temporary_path.unlink()
        published = True
    except (InvalidFMSaveError, zstandard.ZstdError):
        raise
    except OSError as exc:
        raise FMFWriteError("Could not write the rebuilt FMF archive: {}".format(exc)) from exc
    finally:
        if descriptor_open:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if not published:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass

    replaced_entries = tuple(
        entry.path for entry in archive.entries if entry.path in resolved_replacements
    )
    return FMFRepackResult(
        output_path=destination,
        replaced_entries=replaced_entries,
    )

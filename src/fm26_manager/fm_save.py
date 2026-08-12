from __future__ import annotations

import io
import json
import mmap
import re
import struct
import tempfile
from array import array
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import (
    BinaryIO,
    Callable,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
)

import zstandard

from .schema import StandardPlayer


FMF_PREFIX = b"\x02\x01fmf.\x08\x00\x00"
PRIMARY_HEADER_SIZE = 26
TAD_PREFIX = b"\x03\x01tad."
TMC_PREFIX = b"\x03\x01tmc."
PERSON_CHANGE_SIGNATURE = b"\x01\x0a\x06\x00\x00\x00yttd"
MAX_INDEX_SIZE = 32 * 1024 * 1024
MAX_STRING_SIZE = 1024 * 1024
MAX_PERSON_NAME_SIZE = 16 * 1024
MAX_PERSON_RECORD_SIZE = 32 * 1024 * 1024
MAX_BASE_DATABASE_SIZE = 1024 * 1024 * 1024

# The cursor may advance after either the verified 12-byte repeated-UID marker
# or the 8-byte minimum prefix used to recognize sequential generated UIDs.
# This boundary-search width is independent of the player type tag, whose
# observed FM26 save position is fixed at byte 12 of a bounded record slice.
_REPEATED_UID_SEARCH_PREFIX_SIZE = 12
_SEQUENTIAL_UID_SEARCH_PREFIX_SIZE = 8
_SAVED_PERSON_TYPE_OFFSET = 12
_SAVED_PERSON_KIND_BY_TYPE_CODE = {
    2: "actual",
    3: "player_and_non_player",
    7: "virtual",
}
_ACTIVE_SAVED_PERSON_KINDS = frozenset({"actual", "player_and_non_player"})


def _is_active_saved_person_kind(player_kind: str) -> bool:
    return player_kind in _ACTIVE_SAVED_PERSON_KINDS


class FMSaveError(Exception):
    """FM 세이브를 안전하게 읽지 못했을 때 발생하는 오류."""


class InvalidFMSaveError(FMSaveError):
    pass


class FMSaveEntryError(FMSaveError):
    pass


@dataclass(frozen=True)
class FMSaveHeader:
    index_relative_offset: int
    index_offset: int
    metadata: int
    flags: int
    file_size: int


@dataclass(frozen=True)
class ArchiveEntry:
    name: str
    directory: str
    compressed_offset: int
    compressed_size: int
    uncompressed_size: int
    timestamp_created: int
    timestamp_modified: int

    @property
    def path(self) -> str:
        return "{}/{}".format(self.directory, self.name) if self.directory else self.name


@dataclass(frozen=True)
class MemoryPool:
    type_name: str
    object_count: int


@dataclass(frozen=True)
class FMSaveProbe:
    path: str
    header: FMSaveHeader
    archive_title: str
    entry_count: int
    memory_pool_count: int
    populated_pool_count: int
    object_count: int
    selected_counts: Dict[str, int]

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)


@dataclass(frozen=True)
class FMSavePlayerExtraction:
    """검증된 선수 플래그를 가진 세이브 인물 레코드의 추출 결과."""

    players: Tuple[StandardPlayer, ...]
    expected_player_count: int
    decoded_player_count: int
    decoded_actual_player_count: int
    decoded_player_and_non_player_count: int
    decoded_virtual_player_count: int
    unresolved_player_count: int
    generated_player_count: int
    field_coverage: Dict[str, int]


@dataclass(frozen=True)
class InstalledFMDatabase:
    """macOS FM26 설치에 포함된 공식 데이터베이스 묶음."""

    basic_people_database: Path
    people_database: Path
    language_database: Optional[Path] = None


@dataclass(frozen=True)
class PersonChange:
    unique_id: int
    property_code: str
    value: object


@dataclass
class ChangedPersonProfile:
    unique_id: int
    first_name: str = ""
    surname: str = ""
    full_name: str = ""
    common_name: str = ""
    short_name: str = ""
    ethnicity: Optional[int] = None

    @property
    def display_name(self) -> str:
        return (
            self.common_name
            or self.full_name
            or " ".join(part for part in (self.first_name, self.surname) if part)
            or self.short_name
        )


@dataclass(frozen=True)
class PersonNameTable:
    """game_db.dat 안의 순차 PERSON_NAME 문자열 테이블 위치."""

    start_offset: int
    end_offset: int
    count: int


@dataclass(frozen=True)
class PersonRecord:
    """game_db.dat의 완전히 경계 지어진 인물 페이로드와 식별자.

    FM26에서 인물의 ``index``와 ``unique_id``는 해당 페이로드 뒤의
    트레일링 헤더에 있다. 따라서 ``[start_offset, end_offset)``는 이전
    헤더의 시작에서 현재 인물 헤더의 시작 직전까지이고,
    ``index``·``unique_id``·``uid_repeated``는 ``end_offset``의 헤더에서
    읽은 값이다. 첫 헤더 앞의 바이트와 다음 경계가 없는 마지막
    헤더 뒤의 바이트는 임의로 인물 레코드로 간주하지 않는다.

    이 레코드만으로는 선수/스태프를 구분할 수 없다. ``uid_repeated``는
    직렬화 방식의 차이를 보존하는 진단 값이며 생성선수 판정값이 아니다.
    """

    index: int
    unique_id: int
    start_offset: int
    end_offset: int
    uid_repeated: bool


@dataclass(frozen=True)
class GameDatabaseIndex:
    person_name_tables: Tuple[PersonNameTable, ...]
    expected_person_name_count: int
    indexed_person_name_count: int
    person_slot_capacity: int
    person_record_preamble_size: int
    person_records: Tuple[PersonRecord, ...]

    @property
    def person_record_count(self) -> int:
        return len(self.person_records)

    def to_json(self) -> str:
        summary = {
            "person_name_tables": [asdict(table) for table in self.person_name_tables],
            "expected_person_name_count": self.expected_person_name_count,
            "indexed_person_name_count": self.indexed_person_name_count,
            "person_slot_capacity": self.person_slot_capacity,
            "person_record_preamble_size": self.person_record_preamble_size,
            "person_record_count": self.person_record_count,
            "person_record_boundary_model": "uid_from_trailing_header",
            "first_person_index": self.person_records[0].index if self.person_records else None,
            "last_person_index": self.person_records[-1].index if self.person_records else None,
            "first_person_uid": self.person_records[0].unique_id if self.person_records else None,
            "last_person_uid": self.person_records[-1].unique_id if self.person_records else None,
        }
        return json.dumps(summary, ensure_ascii=False, indent=2)


class _BufferCursor:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.position = 0

    @property
    def remaining(self) -> int:
        return len(self.data) - self.position

    def read(self, size: int) -> bytes:
        if size < 0 or size > self.remaining:
            raise InvalidFMSaveError("FM 아카이브 색인이 잘렸거나 손상되었습니다.")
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
        if size > MAX_STRING_SIZE:
            raise InvalidFMSaveError("FM 아카이브 색인의 문자열 길이가 비정상적입니다.")
        raw = self.read(size)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidFMSaveError("FM 아카이브 색인의 문자열 인코딩이 잘못되었습니다.") from exc


class _LimitedReader(io.RawIOBase):
    """원본 파일의 지정 구간 밖을 zstd가 읽지 못하게 막는다."""

    def __init__(self, handle: BinaryIO, size: int) -> None:
        super().__init__()
        self.handle = handle
        self.remaining = size

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: bytearray) -> int:
        if self.remaining <= 0:
            return 0
        size = min(len(buffer), self.remaining)
        data = self.handle.read(size)
        if not data:
            self.remaining = 0
            return 0
        buffer[: len(data)] = data
        self.remaining -= len(data)
        return len(data)


class FMSaveArchive:
    """FM26 `.fm`의 FMF 컨테이너를 원본 수정 없이 읽는 아카이브 리더."""

    def __init__(self, path: Path, container_offset: int = 0) -> None:
        self.path = Path(path).expanduser().resolve()
        if container_offset < 0:
            raise ValueError("container_offset은 0 이상이어야 합니다.")
        self.container_offset = container_offset
        self.header = self._read_header()
        self.archive_title, self.entries = self._read_index()
        self._entries_by_path = {entry.path: entry for entry in self.entries}
        self._entries_by_name: Dict[str, List[ArchiveEntry]] = {}
        for entry in self.entries:
            self._entries_by_name.setdefault(entry.name, []).append(entry)

    def _read_header(self) -> FMSaveHeader:
        try:
            physical_file_size = self.path.stat().st_size
            file_size = physical_file_size - self.container_offset
            with self.path.open("rb") as handle:
                handle.seek(self.container_offset)
                raw = handle.read(PRIMARY_HEADER_SIZE)
        except OSError as exc:
            raise InvalidFMSaveError("FM 세이브 파일을 읽을 수 없습니다: {}".format(exc)) from exc

        if len(raw) != PRIMARY_HEADER_SIZE or raw[: len(FMF_PREFIX)] != FMF_PREFIX:
            raise InvalidFMSaveError("FM26 FMF 세이브 헤더를 찾지 못했습니다.")

        index_relative_offset = struct.unpack_from("<Q", raw, 9)[0]
        metadata = struct.unpack_from("<Q", raw, 17)[0]
        flags = raw[25]
        index_offset = len(FMF_PREFIX) + index_relative_offset
        if not PRIMARY_HEADER_SIZE <= index_offset <= file_size - len(FMF_PREFIX) - 4:
            raise InvalidFMSaveError("FM 세이브의 아카이브 색인 위치가 잘못되었습니다.")

        try:
            with self.path.open("rb") as handle:
                handle.seek(self.container_offset + index_offset)
                footer_prefix = handle.read(len(FMF_PREFIX))
        except OSError as exc:
            raise InvalidFMSaveError("FM 세이브 색인을 읽을 수 없습니다: {}".format(exc)) from exc
        if footer_prefix != FMF_PREFIX:
            raise InvalidFMSaveError("FM 세이브의 아카이브 색인 헤더를 찾지 못했습니다.")

        return FMSaveHeader(
            index_relative_offset=index_relative_offset,
            index_offset=index_offset,
            metadata=metadata,
            flags=flags,
            file_size=file_size,
        )

    def _read_index(self) -> Tuple[str, List[ArchiveEntry]]:
        index_data_offset = self.header.index_offset + len(FMF_PREFIX)
        compressed_size = self.header.file_size - index_data_offset
        try:
            with self.path.open("rb") as handle:
                handle.seek(self.container_offset + index_data_offset)
                compressed = handle.read(compressed_size)
            index_data = zstandard.ZstdDecompressor().decompress(
                compressed, max_output_size=MAX_INDEX_SIZE
            )
        except (OSError, zstandard.ZstdError) as exc:
            raise InvalidFMSaveError("FM 세이브의 아카이브 색인을 풀 수 없습니다.") from exc

        cursor = _BufferCursor(index_data)
        title = cursor.text()
        entries = self._read_entry_group(cursor, directory="")
        directory_count = cursor.uint32()
        if directory_count > 100_000:
            raise InvalidFMSaveError("FM 세이브의 디렉터리 개수가 비정상적입니다.")
        for _ in range(directory_count):
            directory = cursor.text()
            entries.extend(self._read_entry_group(cursor, directory=directory))

        for entry in entries:
            end = entry.compressed_offset + entry.compressed_size
            payload_size = self.header.index_offset - PRIMARY_HEADER_SIZE
            if entry.compressed_offset < 0 or entry.compressed_size <= 0 or end > payload_size:
                raise InvalidFMSaveError(
                    "FM 세이브 항목 '{}'의 위치가 파일 범위를 벗어납니다.".format(entry.path)
                )
        return title, entries

    @staticmethod
    def _read_entry_group(cursor: _BufferCursor, directory: str) -> List[ArchiveEntry]:
        count = cursor.uint32()
        if count > 10_000_000:
            raise InvalidFMSaveError("FM 세이브의 항목 개수가 비정상적입니다.")
        entries: List[ArchiveEntry] = []
        for _ in range(count):
            name = cursor.text() + cursor.text()
            entries.append(
                ArchiveEntry(
                    name=name,
                    directory=directory,
                    compressed_offset=cursor.uint64(),
                    compressed_size=cursor.uint64(),
                    uncompressed_size=cursor.uint64(),
                    timestamp_created=cursor.int64(),
                    timestamp_modified=cursor.int64(),
                )
            )
        return entries

    def get_entry(self, name: str) -> ArchiveEntry:
        if name in self._entries_by_path:
            return self._entries_by_path[name]
        matches = self._entries_by_name.get(name, [])
        if not matches:
            raise FMSaveEntryError("FM 세이브에서 '{}' 항목을 찾지 못했습니다.".format(name))
        if len(matches) > 1:
            raise FMSaveEntryError(
                "'{}' 이름이 여러 디렉터리에 있습니다. 전체 경로를 지정해 주세요.".format(name)
            )
        return matches[0]

    def iter_entry(self, name: str, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
        entry = self.get_entry(name)
        if chunk_size <= 0:
            raise ValueError("chunk_size는 0보다 커야 합니다.")
        produced = 0
        try:
            with self.path.open("rb") as handle:
                handle.seek(
                    self.container_offset + PRIMARY_HEADER_SIZE + entry.compressed_offset
                )
                limited = io.BufferedReader(_LimitedReader(handle, entry.compressed_size))
                with zstandard.ZstdDecompressor().stream_reader(
                    limited, read_across_frames=True
                ) as reader:
                    while True:
                        chunk = reader.read(chunk_size)
                        if not chunk:
                            break
                        produced += len(chunk)
                        if produced > entry.uncompressed_size:
                            raise FMSaveEntryError(
                                "'{}' 항목의 압축 해제 크기가 색인보다 큽니다.".format(entry.path)
                            )
                        yield chunk
        except (OSError, zstandard.ZstdError) as exc:
            raise FMSaveEntryError("'{}' 항목의 압축을 풀 수 없습니다.".format(entry.path)) from exc
        if produced != entry.uncompressed_size:
            raise FMSaveEntryError(
                "'{}' 항목의 크기가 색인과 다릅니다 ({} != {}).".format(
                    entry.path, produced, entry.uncompressed_size
                )
            )

    def read_entry(self, name: str, max_output_size: Optional[int] = None) -> bytes:
        entry = self.get_entry(name)
        if max_output_size is not None and entry.uncompressed_size > max_output_size:
            raise FMSaveEntryError(
                "'{}' 항목은 허용한 메모리 크기보다 큽니다.".format(entry.path)
            )
        return b"".join(self.iter_entry(name))

    def memory_pools(self) -> List[MemoryPool]:
        data = self.read_entry("memory_pools.dat", max_output_size=16 * 1024 * 1024)
        if not data.startswith(TAD_PREFIX) or len(data) < len(TAD_PREFIX) + 4:
            raise InvalidFMSaveError("memory_pools.dat의 TAD 헤더를 찾지 못했습니다.")

        position = len(TAD_PREFIX)
        reserved, count = struct.unpack_from("<HH", data, position)
        position += 4
        if reserved != 0 or count > 100_000:
            raise InvalidFMSaveError("memory_pools.dat 헤더가 예상한 FM26 형식이 아닙니다.")

        pools: List[MemoryPool] = []
        for _ in range(count):
            if position + 4 > len(data):
                raise InvalidFMSaveError("memory_pools.dat가 도중에 끝났습니다.")
            name_size = struct.unpack_from("<I", data, position)[0]
            position += 4
            if not 1 <= name_size <= 1024 or position + name_size + 4 > len(data):
                raise InvalidFMSaveError("memory_pools.dat의 객체 이름 길이가 잘못되었습니다.")
            try:
                type_name = data[position : position + name_size].decode("ascii")
            except UnicodeDecodeError as exc:
                raise InvalidFMSaveError("memory_pools.dat의 객체 이름이 ASCII가 아닙니다.") from exc
            position += name_size
            object_count = struct.unpack_from("<I", data, position)[0]
            position += 4
            pools.append(MemoryPool(type_name=type_name, object_count=object_count))

        if position != len(data):
            raise InvalidFMSaveError("memory_pools.dat 뒤에 해석하지 못한 데이터가 있습니다.")
        return pools

    def person_changes(self) -> Iterator[PersonChange]:
        data = self.read_entry("person_db_changes.cmt", max_output_size=512 * 1024 * 1024)
        yield from parse_person_changes(data)

    def changed_person_profiles(self) -> List[ChangedPersonProfile]:
        return build_changed_person_profiles(self.person_changes())

    def game_database_index(self) -> GameDatabaseIndex:
        """game_db.dat의 이름 테이블과 인물 레코드 경계를 읽는다.

        FM 원본 세이브는 수정하지 않으며, 이 단계에서는 인물 레코드를 선수로
        단정하지 않는다. 선수 타입과 필드 매핑은 별도의 검증이 필요하다.
        """
        counts = {pool.type_name: pool.object_count for pool in self.memory_pools()}
        expected_person_names = counts.get("PERSON_NAME", 0)
        if expected_person_names <= 0:
            raise InvalidFMSaveError("PERSON_NAME 메모리 풀을 찾지 못했습니다.")
        data = self.read_entry("game_db.dat", max_output_size=512 * 1024 * 1024)
        return index_game_database(data, expected_person_names)

    def game_version(self) -> str:
        """game_info.dat에 기록된 FM 실행/DB 버전을 반환한다."""
        data = self.read_entry("game_info.dat", max_output_size=1024 * 1024)
        if not data.startswith(TAD_PREFIX):
            raise InvalidFMSaveError("game_info.dat의 TAD 헤더를 찾지 못했습니다.")
        match = re.search(rb"\b\d{2}\.\d+\.\d+(?:\+\d+)?\b", data[:256])
        if match is None:
            raise InvalidFMSaveError("game_info.dat에서 FM26 버전을 찾지 못했습니다.")
        return match.group().decode("ascii")


PROBE_TYPES = (
    "NATION",
    "PERSON_NAME",
    "ACTUAL_PLAYER_AND_NON_PLAYER",
    "ACTUAL_PLAYER",
    "VIRTUAL_PLAYER",
    "NEWGEN_TEMPLATE",
)


def probe_fm_save(path: Path) -> FMSaveProbe:
    archive = FMSaveArchive(path)
    pools = archive.memory_pools()
    counts = {pool.type_name: pool.object_count for pool in pools}
    return FMSaveProbe(
        path=str(archive.path),
        header=archive.header,
        archive_title=archive.archive_title,
        entry_count=len(archive.entries),
        memory_pool_count=len(pools),
        populated_pool_count=sum(1 for pool in pools if pool.object_count),
        object_count=sum(pool.object_count for pool in pools),
        selected_counts={name: counts.get(name, 0) for name in PROBE_TYPES},
    )


def _spool_archive_entry_to_mmap(
    archive: FMSaveArchive,
    name: str,
    max_output_size: int,
) -> Tuple[BinaryIO, mmap.mmap]:
    """큰 아카이브 항목을 임시 파일에 풀고 읽기 전용 mmap으로 연다."""
    entry = archive.get_entry(name)
    if entry.uncompressed_size > max_output_size:
        raise FMSaveEntryError("'{}' 항목은 허용한 크기보다 큽니다.".format(name))
    handle = tempfile.TemporaryFile(prefix="fm26-manager-")
    try:
        for chunk in archive.iter_entry(name, chunk_size=4 * 1024 * 1024):
            handle.write(chunk)
        handle.flush()
        mapped = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
    except Exception:
        handle.close()
        raise
    return handle, mapped


def _normalize_game_version(value: str) -> str:
    return value.strip().split("+", 1)[0]


def _default_fm_database_roots() -> Tuple[Path, ...]:
    return (
        Path.home()
        / "Library/Application Support/Steam/steamapps/common/Football Manager 26"
        / "fm.app/Contents/PlugIns/game_plugin.bundle/Contents/Resources/shared/data/database/db",
    )


def _database_version_from_xml(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="strict")
    except (OSError, UnicodeError):
        return ""
    match = re.search(r'<string\s+id="version"\s+value="([^"]+)"', text)
    return match.group(1).strip() if match else ""


def tad_zstd_uncompressed_size(path: Path) -> int:
    """공식 DB의 `TAD + 메타데이터 + zstd` 래퍼를 검증한다."""
    try:
        with Path(path).open("rb") as handle:
            prefix = handle.read(64)
    except OSError as exc:
        raise InvalidFMSaveError("FM 공식 데이터베이스를 읽을 수 없습니다.") from exc
    if len(prefix) < 18 or not prefix.startswith(TAD_PREFIX):
        raise InvalidFMSaveError("FM 공식 데이터베이스의 TAD 헤더를 찾지 못했습니다.")
    if prefix[12:16] != b"\x28\xb5\x2f\xfd":
        raise InvalidFMSaveError("FM 공식 데이터베이스의 zstd 프레임을 찾지 못했습니다.")
    try:
        size = zstandard.frame_content_size(prefix[12:])
    except zstandard.ZstdError as exc:
        raise InvalidFMSaveError("FM 공식 데이터베이스의 zstd 헤더가 잘못되었습니다.") from exc
    if size < 0 or size in {zstandard.CONTENTSIZE_UNKNOWN, zstandard.CONTENTSIZE_ERROR}:
        total = 0
        try:
            with Path(path).open("rb") as handle:
                handle.seek(12)
                with zstandard.ZstdDecompressor().stream_reader(handle) as reader:
                    while True:
                        chunk = reader.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_BASE_DATABASE_SIZE:
                            raise InvalidFMSaveError(
                                "FM 공식 데이터베이스의 압축 해제 크기가 비정상적입니다."
                            )
        except (OSError, zstandard.ZstdError) as exc:
            raise InvalidFMSaveError(
                "FM 공식 데이터베이스의 압축 해제 크기를 확인할 수 없습니다."
            ) from exc
        size = total
    if not 0 < size <= MAX_BASE_DATABASE_SIZE:
        raise InvalidFMSaveError("FM 공식 데이터베이스의 압축 해제 크기가 비정상적입니다.")
    return int(size)


def read_tad_zstd_database(path: Path, max_output_size: int = MAX_BASE_DATABASE_SIZE) -> bytes:
    """설치된 공식 DB 파일을 원본 수정 없이 메모리로 푼다."""
    expected_size = tad_zstd_uncompressed_size(path)
    if expected_size > max_output_size:
        raise InvalidFMSaveError("FM 공식 데이터베이스가 허용한 메모리 크기보다 큽니다.")
    try:
        data = Path(path).read_bytes()
        result = zstandard.ZstdDecompressor().decompress(
            data[12:], max_output_size=max_output_size
        )
    except (OSError, zstandard.ZstdError) as exc:
        raise InvalidFMSaveError("FM 공식 데이터베이스 압축을 풀 수 없습니다.") from exc
    if len(result) != expected_size:
        raise InvalidFMSaveError("FM 공식 데이터베이스의 압축 해제 크기가 다릅니다.")
    return result


def find_installed_fm_database(
    game_version: str, roots: Optional[Tuple[Path, ...]] = None
) -> Optional[InstalledFMDatabase]:
    """세이브 버전과 일치하는 macOS FM26 공식 DB를 자동으로 찾는다."""
    expected_version = _normalize_game_version(game_version)
    for root in roots or _default_fm_database_roots():
        if not root.is_dir():
            continue
        for xml_path in sorted(root.glob("*/*_fm/*_fm.xml"), reverse=True):
            version = _database_version_from_xml(xml_path)
            if _normalize_game_version(version) != expected_version:
                continue
            directory = xml_path.parent
            basic_people_database = directory / "basic_people_db.dat"
            people_database = directory / "people_db.dat"
            if not basic_people_database.is_file() or not people_database.is_file():
                continue
            try:
                tad_zstd_uncompressed_size(basic_people_database)
                tad_zstd_uncompressed_size(people_database)
            except InvalidFMSaveError:
                continue
            language_database = directory / "lang_update_db.dat"
            if not language_database.is_file():
                language_candidates = sorted(
                    root.glob("*/*_fm/lang_db.dat"), reverse=True
                )
                language_database = next(
                    (candidate for candidate in language_candidates if candidate.is_file()),
                    None,
                )
            return InstalledFMDatabase(
                basic_people_database=basic_people_database,
                people_database=people_database,
                language_database=language_database,
            )
    return None


def _person_name_table_at(
    data: bytes, start: int, expected_limit: int, validation_limit: Optional[int] = None
) -> Optional[PersonNameTable]:
    if start < 0 or start + 12 > len(data):
        return None
    count = struct.unpack_from("<I", data, start)[0]
    if count <= 0 or count > expected_limit:
        return None

    position = start + 4
    records_to_check = count if validation_limit is None else min(count, validation_limit)
    for expected_index in range(records_to_check):
        if position + 8 > len(data):
            return None
        record_index, size = struct.unpack_from("<II", data, position)
        position += 8
        if record_index != expected_index or size > MAX_PERSON_NAME_SIZE:
            return None
        if position + size > len(data):
            return None
        try:
            data[position : position + size].decode("utf-8")
        except UnicodeDecodeError:
            return None
        position += size

    if validation_limit is not None and count > records_to_check:
        return PersonNameTable(start_offset=start, end_offset=-1, count=count)
    return PersonNameTable(start_offset=start, end_offset=position, count=count)


def _person_name_table_chain(
    data: bytes, start: int, expected_person_names: int
) -> Tuple[PersonNameTable, ...]:
    tables: List[PersonNameTable] = []
    position = start
    indexed_count = 0
    while len(tables) < 8 and indexed_count < expected_person_names:
        table = _person_name_table_at(
            data,
            position,
            expected_limit=expected_person_names - indexed_count,
        )
        if table is None:
            break
        tables.append(table)
        indexed_count += table.count
        position = table.end_offset
    return tuple(tables)


def _find_person_name_tables(
    data: bytes, expected_person_names: int
) -> Tuple[PersonNameTable, ...]:
    if data[: len(TAD_PREFIX)] != TAD_PREFIX:
        raise InvalidFMSaveError("game_db.dat의 TAD 헤더를 찾지 못했습니다.")
    if expected_person_names <= 0:
        raise InvalidFMSaveError("PERSON_NAME 개수가 올바르지 않습니다.")

    minimum_count = max(1, min(10_000, expected_person_names // 100))
    acceptable_gap = max(256, expected_person_names // 10_000)
    zero_index = struct.pack("<I", 0)
    best: Tuple[PersonNameTable, ...] = ()
    best_gap = expected_person_names + 1
    search_position = len(TAD_PREFIX) + 4

    while True:
        index_position = data.find(zero_index, search_position)
        if index_position < 0:
            break
        start = index_position - 4
        search_position = index_position + 1
        if start < len(TAD_PREFIX):
            continue
        count = struct.unpack_from("<I", data, start)[0]
        if not minimum_count <= count <= expected_person_names:
            continue
        quick = _person_name_table_at(
            data,
            start,
            expected_limit=expected_person_names,
            validation_limit=32,
        )
        if quick is None:
            continue
        chain = _person_name_table_chain(data, start, expected_person_names)
        indexed_count = sum(table.count for table in chain)
        gap = expected_person_names - indexed_count
        if 0 <= gap < best_gap:
            best = chain
            best_gap = gap
            if gap == 0:
                break

    if not best or best_gap > acceptable_gap:
        raise InvalidFMSaveError(
            "game_db.dat에서 PERSON_NAME 문자열 테이블을 안전하게 찾지 못했습니다."
        )
    return best


def _valid_person_uid(value: int) -> bool:
    return 0 < value < 0xFFF00000


def _find_first_person_record(data: bytes, start: int) -> Optional[Tuple[int, int, bool]]:
    stop = min(len(data) - _REPEATED_UID_SEARCH_PREFIX_SIZE, start + 1024)
    for position in range(start, stop + 1):
        index, unique_id, repeated = struct.unpack_from("<III", data, position)
        if index == 0 and _valid_person_uid(unique_id) and unique_id == repeated:
            following = _find_next_person_record(
                data,
                position + _REPEATED_UID_SEARCH_PREFIX_SIZE,
                next_index=1,
                previous_uid=unique_id,
            )
            if following is not None and following[1] >= unique_id:
                return position, unique_id, True
    return None


def _find_next_person_record(
    data: bytes, start: int, next_index: int, previous_uid: int
) -> Optional[Tuple[int, int, bool]]:
    needle = struct.pack("<I", next_index)
    stop = min(len(data), start + MAX_PERSON_RECORD_SIZE)
    position = start
    while True:
        position = data.find(needle, position, stop)
        if position < 0 or position + 8 > len(data):
            return None
        unique_id = struct.unpack_from("<I", data, position + 4)[0]
        if _valid_person_uid(unique_id):
            uid_repeated = (
                position + _REPEATED_UID_SEARCH_PREFIX_SIZE <= len(data)
                and data[position + 4 : position + 8]
                == data[position + 8 : position + _REPEATED_UID_SEARCH_PREFIX_SIZE]
            )
            sequential_new_uid = previous_uid >= 2_000_000_000 and unique_id == previous_uid + 1
            if uid_repeated or sequential_new_uid:
                return position, unique_id, uid_repeated
        position += 1


def _person_record_search_prefix_size(uid_repeated: bool) -> int:
    """Return the verified prefix width used to seek the next record boundary."""
    return (
        _REPEATED_UID_SEARCH_PREFIX_SIZE
        if uid_repeated
        else _SEQUENTIAL_UID_SEARCH_PREFIX_SIZE
    )


def _index_person_records(
    data: bytes, table_end: int
) -> Tuple[int, int, Tuple[PersonRecord, ...]]:
    if table_end + 4 > len(data):
        raise InvalidFMSaveError("PERSON_NAME 테이블 뒤의 인물 슬롯 정보가 잘렸습니다.")
    person_slot_capacity = struct.unpack_from("<I", data, table_end)[0]
    if not 1 <= person_slot_capacity <= 10_000_000:
        raise InvalidFMSaveError("game_db.dat의 인물 슬롯 개수가 비정상적입니다.")

    first = _find_first_person_record(data, table_end + 4)
    if first is None:
        raise InvalidFMSaveError("game_db.dat에서 첫 인물 레코드를 찾지 못했습니다.")
    position, unique_id, uid_repeated = first
    preamble_size = position - (table_end + 4)
    records: List[PersonRecord] = []

    for next_index in range(1, person_slot_capacity):
        search_prefix_size = _person_record_search_prefix_size(uid_repeated)
        found = _find_next_person_record(
            data,
            position + search_prefix_size,
            next_index,
            unique_id,
        )
        if found is None:
            break
        next_position, next_uid, next_uid_repeated = found
        # FM26의 식별 헤더는 페이로드 뒤에 붙는다. 현재 헤더에서
        # 다음 헤더 직전까지의 바이트는 다음 헤더가 가리키는
        # 인물의 페이로드다. 따라서 첫 헤더 자체의 UID를 추측하거나,
        # 다음 경계가 없는 마지막 헤더 뒤를 레코드로 만들지 않는다.
        records.append(
            PersonRecord(
                index=next_index,
                unique_id=next_uid,
                start_offset=position,
                end_offset=next_position,
                uid_repeated=next_uid_repeated,
            )
        )
        position = next_position
        unique_id = next_uid
        uid_repeated = next_uid_repeated

    return person_slot_capacity, preamble_size, tuple(records)


def index_game_database(data: bytes, expected_person_names: int) -> GameDatabaseIndex:
    """FM26 game_db.dat의 검증된 이름·인물 색인을 만든다.

    레코드 타입과 선수 필드는 아직 포함하지 않는다. 고유번호가 있다는 이유로
    인물 레코드를 선수 또는 생성선수로 간주하면 안 된다.
    """
    tables = _find_person_name_tables(data, expected_person_names)
    table_end = tables[-1].end_offset
    person_slot_capacity, preamble_size, records = _index_person_records(data, table_end)
    return GameDatabaseIndex(
        person_name_tables=tables,
        expected_person_name_count=expected_person_names,
        indexed_person_name_count=sum(table.count for table in tables),
        person_slot_capacity=person_slot_capacity,
        person_record_preamble_size=preamble_size,
        person_records=records,
    )


def scan_saved_active_player_unique_ids(
    data: bytes, expected_person_names: int
) -> FrozenSet[int]:
    """PersonRecord 객체를 만들지 않고 활성 선수 UID만 1차 스캔한다."""
    tables = _find_person_name_tables(data, expected_person_names)
    table_end = tables[-1].end_offset
    if table_end + 4 > len(data):
        raise InvalidFMSaveError("PERSON_NAME 테이블 뒤의 인물 슬롯 정보가 잘렸습니다.")
    person_slot_capacity = struct.unpack_from("<I", data, table_end)[0]
    if not 1 <= person_slot_capacity <= 10_000_000:
        raise InvalidFMSaveError("game_db.dat의 인물 슬롯 개수가 비정상적입니다.")
    first = _find_first_person_record(data, table_end + 4)
    if first is None:
        raise InvalidFMSaveError("game_db.dat에서 첫 인물 레코드를 찾지 못했습니다.")
    position, unique_id, uid_repeated = first
    active_unique_ids = set()
    for next_index in range(1, person_slot_capacity):
        found = _find_next_person_record(
            data,
            position + _person_record_search_prefix_size(uid_repeated),
            next_index,
            unique_id,
        )
        if found is None:
            break
        next_position, next_uid, next_uid_repeated = found
        if (
            next_position - position > _SAVED_PERSON_TYPE_OFFSET
            and _is_active_saved_person_kind(
                _SAVED_PERSON_KIND_BY_TYPE_CODE.get(
                    data[position + _SAVED_PERSON_TYPE_OFFSET], ""
                )
            )
        ):
            active_unique_ids.add(next_uid)
        position, unique_id, uid_repeated = (
            next_position,
            next_uid,
            next_uid_repeated,
        )
    return frozenset(active_unique_ids)


def read_person_name_tables(
    data: bytes, index: GameDatabaseIndex
) -> Tuple[Tuple[str, ...], ...]:
    """색인된 PERSON_NAME 테이블을 안전하게 문자열 배열로 읽는다."""
    result: List[Tuple[str, ...]] = []
    for table in index.person_name_tables:
        position = table.start_offset + 4
        values: List[str] = []
        for expected_index in range(table.count):
            if position + 8 > table.end_offset:
                raise InvalidFMSaveError("PERSON_NAME 테이블이 도중에 끝났습니다.")
            record_index, size = struct.unpack_from("<II", data, position)
            position += 8
            if record_index != expected_index or position + size > table.end_offset:
                raise InvalidFMSaveError("PERSON_NAME 테이블 색인이 올바르지 않습니다.")
            try:
                values.append(data[position : position + size].decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise InvalidFMSaveError(
                    "PERSON_NAME 테이블 문자열 인코딩이 잘못되었습니다."
                ) from exc
            position += size
        if position != table.end_offset:
            raise InvalidFMSaveError("PERSON_NAME 테이블 끝 위치가 일치하지 않습니다.")
        result.append(tuple(values))
    return tuple(result)


# The identity block starts after the fixed player header.  The byte position
# is structural validation only; the former position/attribute decoder is not
# part of the localization/facepack parser.
SAVED_PERSON_IDENTITY_MINIMUM_OFFSET = 112


@dataclass(frozen=True)
class SavedPersonIdentity:
    display_name: str
    first_name: str
    surname: str
    full_or_common_name: str
    nationality_code: Optional[int]
    ethnicity_code: Optional[int]
    block_offset: int

    @property
    def component_name(self) -> str:
        """Return FM's given-name and surname fields, ignoring display aliases."""
        return " ".join(
            part.strip() for part in (self.first_name, self.surname) if part.strip()
        )


def _select_person_original_name(
    official_name: str,
    profile: Optional[ChangedPersonProfile],
    identity: Optional[SavedPersonIdentity],
) -> Tuple[str, str, str, str]:
    """Select a stable full name instead of FM's nickname/display-name field.

    ``people_db.dat`` sometimes exposes only a short label such as ``A. Atef``.
    The saved PERSON_NAME first-name and surname references are more specific and
    are also the fields edited separately in FM Editor.  A per-save change to one
    component overrides only that component; display/common names are fallbacks.
    """
    saved_first = identity.first_name.strip() if identity else ""
    saved_surname = identity.surname.strip() if identity else ""
    changed_first = profile.first_name.strip() if profile else ""
    changed_surname = profile.surname.strip() if profile else ""
    first_name = changed_first or saved_first
    surname = changed_surname or saved_surname
    component_name = " ".join(
        part for part in (first_name, surname) if part
    )
    changed_name = profile.display_name.strip() if profile else ""
    normalized_official_name = official_name.strip()
    if component_name:
        component_has_initial = re.search(
            r"(?:^|\s)(?:[A-Za-z]\.){1,4}(?=\s|[A-ZÀ-ÖØ-Þ]|$)",
            component_name,
        )
        official_has_initial = re.search(
            r"(?:^|\s)(?:[A-Za-z]\.){1,4}(?=\s|[A-ZÀ-ÖØ-Þ]|$)",
            normalized_official_name,
        )
        if (
            component_has_initial
            and normalized_official_name
            and not official_has_initial
        ):
            return (
                normalized_official_name,
                "official_people_db_full_name_fallback",
                first_name,
                surname,
            )
        return component_name, "person_name_components", first_name, surname

    if changed_name:
        return changed_name, "person_db_changes", first_name, surname

    if normalized_official_name:
        return (
            normalized_official_name,
            "official_people_db",
            first_name,
            surname,
        )

    saved_name = identity.display_name.strip() if identity else ""
    if saved_name:
        return saved_name, "save_person_name_refs", first_name, surname
    return "", "unresolved", first_name, surname


ETHNICITY_NAMES = {
    0: "북유럽계",
    1: "지중해·히스패닉계",
    2: "북아프리카·중동계",
    3: "아프리카·카리브계",
    4: "아시아계",
    5: "동남아시아계",
    6: "태평양 도서계",
    7: "아메리카 원주민계",
    8: "호주 원주민계",
    9: "혼혈",
    10: "동아시아계",
}

SKIN_TONE_NAMES = {
    **{code: "백색 피부 {}".format(code + 1) for code in range(5)},
    **{code: "라틴 피부 {}".format(code - 4) for code in range(5, 12)},
    **{code: "아프리카 피부 {}".format(code - 11) for code in range(12, 20)},
}


def decode_saved_person_identity(
    raw_record: bytes,
    name_tables: Tuple[Tuple[str, ...], ...],
) -> Optional[SavedPersonIdentity]:
    """활성 인물 레코드의 이름·주국가·인종 블록을 읽는다.

    FM26은 이름을 첫 이름/성/전체·통용 이름의 세 PERSON_NAME 풀 색인으로
    저장한다. 같은 바이트 패턴이 다른 필드 안에서도 우연히 나올 수 있어
    문자열 색인, 내부 날짜 구조, 인종 및 피부색 enum을 모두 검증한 마지막
    블록만 쓴다. 날짜는 구조 검증에만 사용하고 추출 결과로 내보내지 않는다.
    """
    if len(name_tables) < 3 or len(raw_record) < 148:
        return None
    first_names, surnames, full_names = name_tables[:3]
    minimum_offset = SAVED_PERSON_IDENTITY_MINIMUM_OFFSET
    zero_block = b"\x00\x00\x00\x00"
    search_position = minimum_offset + 15
    selected: Optional[SavedPersonIdentity] = None

    while True:
        zero_position = raw_record.find(zero_block, search_position)
        if zero_position < 0:
            break
        search_position = zero_position + 1
        block = zero_position - 15
        if block < minimum_offset or block + 36 > len(raw_record):
            continue
        if raw_record[block + 4] or raw_record[block + 9] or raw_record[block + 14]:
            continue

        first_index = struct.unpack_from("<I", raw_record, block)[0]
        surname_index = struct.unpack_from("<I", raw_record, block + 5)[0]
        full_index = struct.unpack_from("<I", raw_record, block + 10)[0]
        if not (0 < first_index < len(first_names)):
            continue
        if not (0 < surname_index < len(surnames)):
            continue
        if full_index != 0xFFFFFFFF and not (0 <= full_index < len(full_names)):
            continue

        day_of_year, year = struct.unpack_from("<HH", raw_record, block + 19)
        if year == 1900 or not (1850 <= year <= 2300 and 1 <= day_of_year <= 366):
            continue
        try:
            birth_date = date(year, 1, 1) + timedelta(days=day_of_year - 1)
        except (OverflowError, ValueError):
            continue
        if birth_date.year != year:
            continue

        ethnicity = raw_record[block + 24]
        skin_tone = raw_record[block + 27]
        if ethnicity not in ETHNICITY_NAMES and ethnicity != 0xFF:
            continue
        if skin_tone not in SKIN_TONE_NAMES and skin_tone != 0xFF:
            continue

        first_name = first_names[first_index].strip()
        surname = surnames[surname_index].strip()
        full_name = (
            full_names[full_index].strip() if full_index != 0xFFFFFFFF else ""
        )
        display_name = full_name or " ".join(
            part for part in (first_name, surname) if part
        )
        if not display_name:
            continue
        nationality_code = struct.unpack_from("<I", raw_record, block + 32)[0]
        selected = SavedPersonIdentity(
            display_name=display_name,
            first_name=first_name,
            surname=surname,
            full_or_common_name=full_name,
            nationality_code=(
                None if nationality_code == 0xFFFFFFFF else nationality_code
            ),
            ethnicity_code=None if ethnicity == 0xFF else ethnicity,
            block_offset=block,
        )
    return selected


def decode_english_nation_names(data: bytes) -> Tuple[str, ...]:
    """FM26 영어 언어 DB의 NATION 레코드를 세이브 풀 순서로 읽는다."""
    if not data.startswith(TAD_PREFIX) or len(data) < 12:
        raise InvalidFMSaveError("FM 영어 국가명 테이블의 TAD 헤더가 없습니다.")
    count = struct.unpack_from("<I", data, 8)[0]
    if not 1 <= count <= 1000:
        raise InvalidFMSaveError("FM 영어 국가명 개수가 비정상적입니다.")

    position = 12
    names: List[str] = []

    def read_text() -> str:
        nonlocal position
        if position + 4 > len(data):
            raise InvalidFMSaveError("FM 영어 국가명 테이블이 도중에 끝났습니다.")
        size = struct.unpack_from("<I", data, position)[0]
        position += 4
        if size > MAX_STRING_SIZE or position + size > len(data):
            raise InvalidFMSaveError("FM 영어 국가명 문자열 길이가 잘못되었습니다.")
        try:
            value = data[position : position + size].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidFMSaveError("FM 영어 국가명 인코딩이 잘못되었습니다.") from exc
        position += size
        return value

    for _ in range(count):
        if position + 4 > len(data):
            raise InvalidFMSaveError("FM 영어 국가명 레코드가 도중에 끝났습니다.")
        position += 4  # NATION 고유번호
        long_name = read_text()
        position += 1  # 영문 문법 플래그
        short_name = read_text()
        position += 1  # 영문 문법 플래그
        read_text()  # FIFA 3자 코드
        read_text()  # 국적 형용사
        position += 1  # 영문 문법 플래그
        if position > len(data):
            raise InvalidFMSaveError("FM 영어 국가명 문법 플래그가 잘렸습니다.")
        names.append(short_name or long_name)
    if position != len(data):
        raise InvalidFMSaveError("FM 영어 국가명 테이블 끝 위치가 일치하지 않습니다.")
    return tuple(names)


def read_installed_nation_names(database: InstalledFMDatabase) -> Tuple[str, ...]:
    if database.language_database is None:
        return ()
    archive = FMSaveArchive(database.language_database, container_offset=12)
    return decode_english_nation_names(
        archive.read_entry("8_9.dat", max_output_size=4 * 1024 * 1024)
    )


def index_basic_people_record_uid_array(data: bytes) -> array:
    """대형 공식 UID 순서를 32비트 compact array로 읽는다."""
    if len(data) < 24:
        raise InvalidFMSaveError("basic_people_db.dat가 비어 있거나 잘렸습니다.")
    first = _find_first_person_record(data, 0)
    if first is None:
        raise InvalidFMSaveError("basic_people_db.dat에서 첫 인물 레코드를 찾지 못했습니다.")
    position, unique_id, uid_repeated = first
    unique_ids = array("I", (unique_id,))
    next_index = 1
    while True:
        found = _find_next_person_record(
            data,
            position + _person_record_search_prefix_size(uid_repeated),
            next_index=next_index,
            previous_uid=unique_id,
        )
        if found is None:
            break
        position, unique_id, uid_repeated = found
        unique_ids.append(unique_id)
        next_index += 1
    if len(unique_ids) < 2:
        raise InvalidFMSaveError("basic_people_db.dat의 인물 색인이 비정상적으로 작습니다.")
    if len(data) - position > MAX_PERSON_RECORD_SIZE:
        raise InvalidFMSaveError("basic_people_db.dat 인물 색인이 도중에 끊겼습니다.")
    return unique_ids


def index_basic_people_unique_ids(data: bytes) -> FrozenSet[int]:
    """공식 인물 고유번호 집합을 반환한다."""
    return frozenset(index_basic_people_record_uid_array(data))


_REPEATED_UID_HEADER = re.compile(rb"(.{4})(.{4})\2", re.DOTALL)
_LENGTH_PREFIX = re.compile(rb"[\x02-\xff]\x00\x00\x00")


def _nearest_length_prefixed_name(data: bytes, header_position: int) -> str:
    """공식 인물 헤더 앞에서 가장 가까운 UTF-8 전체 이름을 찾는다."""
    start = max(0, header_position - 8192)
    result = ""
    for match in _LENGTH_PREFIX.finditer(data, start, header_position):
        position = match.start()
        size = data[position]
        end = position + 4 + size
        if end > header_position:
            continue
        try:
            value = data[position + 4 : end].decode("utf-8").strip()
        except UnicodeDecodeError:
            continue
        if (
            2 <= len(value) <= 120
            and sum(character.isalpha() for character in value) >= 2
            and all(character.isprintable() for character in value)
        ):
            result = value
    return result


def _iter_repeated_uid_header_positions(data: bytes) -> Iterator[int]:
    """정렬이 다른 중첩 후보를 건너뛰지 않고 UID 반복 헤더를 찾는다."""
    position = 0
    while True:
        match = _REPEATED_UID_HEADER.search(data, position)
        if match is None:
            return
        yield match.start()
        position = match.start() + 1


def extract_official_person_names_from_database(
    path: Path,
    official_uids_by_record_index: Sequence[int],
    target_unique_ids: FrozenSet[int],
) -> Dict[int, str]:
    """압축된 공식 people DB를 스트리밍하며 대상 선수 이름만 읽는다.

    수백 MB 전체를 동시에 올리지 않아 macOS 앱 패키지에서도 메모리 급증을
    피한다. 헤더 앞 이름 탐색에 필요한 8 KiB와 경계 12바이트만 유지한다.
    """
    if not target_unique_ids:
        return {}
    tad_zstd_uncompressed_size(path)
    names: Dict[int, str] = {}
    record_count = len(official_uids_by_record_index)
    carry = b""
    total_read = 0
    next_header_start = 0
    keep_size = 8192 + 12
    try:
        with Path(path).open("rb") as handle:
            handle.seek(12)
            with zstandard.ZstdDecompressor().stream_reader(handle) as reader:
                while True:
                    chunk = reader.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    block_start = total_read - len(carry)
                    block = carry + chunk
                    total_read += len(chunk)
                    for position in _iter_repeated_uid_header_positions(block):
                        absolute_position = block_start + position
                        if absolute_position < next_header_start:
                            continue
                        record_index, unique_id = struct.unpack_from(
                            "<II", block, position
                        )
                        if (
                            record_index >= record_count
                            or official_uids_by_record_index[record_index] != unique_id
                            or unique_id not in target_unique_ids
                        ):
                            continue
                        name = _nearest_length_prefixed_name(block, position)
                        if name:
                            names[unique_id] = name
                            if len(names) == len(target_unique_ids):
                                return names
                    next_header_start = max(next_header_start, total_read - 11)
                    carry = block[-keep_size:]
    except (OSError, zstandard.ZstdError) as exc:
        raise InvalidFMSaveError("FM 공식 인물 DB를 스트리밍할 수 없습니다.") from exc
    return names


def _saved_person_player_kind(raw_record: bytes) -> str:
    """인물 레코드의 검증된 객체 분류값을 선수 종류로 변환한다.

    FM26 26.2 세이브에서 bounded record slice의 13번째 바이트가 2이면
    ACTUAL_PLAYER, 3이면 ACTUAL_PLAYER_AND_NON_PLAYER, 7이면
    VIRTUAL_PLAYER다. 이 고정 위치는 다음 경계를 찾을 때 사용하는
    repeated/sequential UID 검색 prefix 폭과 별개의 포맷 특성이다.
    """
    if len(raw_record) <= _SAVED_PERSON_TYPE_OFFSET:
        return ""
    return _SAVED_PERSON_KIND_BY_TYPE_CODE.get(
        raw_record[_SAVED_PERSON_TYPE_OFFSET], ""
    )


def _decode_saved_person_gender_code(
    raw_record: bytes, player_kind: str
) -> Optional[int]:
    """현재 세이브 BASIC_PERSON suffix의 확정 성별 bit를 읽는다."""
    if not _is_active_saved_person_kind(player_kind) or len(raw_record) < 20:
        return None
    flags = struct.unpack_from("<H", raw_record, len(raw_record) - 8)[0]
    return 1 if flags & 0x1000 else 0


@dataclass(frozen=True)
class _SavedPlayerFact:
    unique_id: int
    gender_code: Optional[int]
    identity: Optional[SavedPersonIdentity]


def extract_players_from_fm_save(
    path: Path,
    progress: Optional[Callable[[int, str], None]] = None,
) -> FMSavePlayerExtraction:
    """macOS에 설치된 같은 버전의 공식 DB와 `.fm`을 병합해 선수를 추출한다.

    선수, 선수·스태프 겸업, 가상 선수 풀을 구분하고 공식 DB의 원어 이름과
    세이브의 이름·국적·성별 코드·인종 코드 변경값만 합친다.
    """
    report = progress or (lambda percent, message: None)
    report(8, "FM26 세이브 아카이브 확인 중…")
    archive = FMSaveArchive(path)
    pools = archive.memory_pools()
    counts = {pool.type_name: pool.object_count for pool in pools}
    game_version = archive.game_version()

    report(18, "세이브 버전과 일치하는 FM26 공식 DB 확인 중…")
    installed_database = find_installed_fm_database(game_version)
    if installed_database is None:
        raise InvalidFMSaveError(
            "세이브 버전 {}과 일치하는 macOS FM26 공식 DB를 찾지 못했습니다.".format(
                game_version
            )
        )

    expected_person_names = counts.get("PERSON_NAME", 0)
    if expected_person_names <= 0:
        raise InvalidFMSaveError("세이브에서 PERSON_NAME 메모리 풀을 찾지 못했습니다.")

    report(28, "game_db.dat 활성 선수 고유번호 확인 중…")
    game_data_file, game_data = _spool_archive_entry_to_mmap(
        archive, "game_db.dat", max_output_size=512 * 1024 * 1024
    )
    player_unique_ids = scan_saved_active_player_unique_ids(
        game_data, expected_person_names
    )
    game_data.close()
    del game_data

    report(36, "공식 인물 고유번호 색인 중…")
    basic_people_data = read_tad_zstd_database(
        installed_database.basic_people_database,
        max_output_size=256 * 1024 * 1024,
    )
    official_uids_by_record_index = index_basic_people_record_uid_array(
        basic_people_data
    )
    del basic_people_data
    official_player_ids = frozenset(
        unique_id
        for unique_id in official_uids_by_record_index
        if unique_id in player_unique_ids
    )
    del player_unique_ids

    report(43, "공식 people_db.dat 원어 이름 복원 중…")
    official_names = extract_official_person_names_from_database(
        installed_database.people_database,
        official_uids_by_record_index,
        official_player_ids,
    )
    del official_uids_by_record_index

    report(52, "game_db.dat 인물·선수 신원 필드 색인 중…")
    game_data = mmap.mmap(game_data_file.fileno(), 0, access=mmap.ACCESS_READ)
    database_index = index_game_database(game_data, expected_person_names)
    person_name_tables = read_person_name_tables(game_data, database_index)

    report(57, "설치된 FM26 국가명 테이블 확인 중…")
    nation_names = read_installed_nation_names(installed_database)

    report(61, "세이브 이름·인종 변경 병합 중…")
    profiles = {
        profile.unique_id: profile for profile in archive.changed_person_profiles()
    }

    report(66, "전체 선수·겸업·가상 선수 레코드 분리 중…")
    player_facts: List[_SavedPlayerFact] = []
    actual_count = 0
    player_and_non_player_count = 0
    virtual_count = 0
    for record in database_index.person_records:
        raw_record = game_data[record.start_offset : record.end_offset]
        player_kind = _saved_person_player_kind(raw_record)
        if not player_kind:
            continue

        if not _is_active_saved_person_kind(player_kind):
            virtual_count += 1
            # VIRTUAL_PLAYER records are allocation/template slots, not visible
            # people ready for naming, Koreanization, or face assignment.
            continue
        if player_kind == "actual":
            actual_count += 1
        else:
            player_and_non_player_count += 1

        gender_code = _decode_saved_person_gender_code(raw_record, player_kind)
        identity = decode_saved_person_identity(raw_record, person_name_tables)

        player_facts.append(
            _SavedPlayerFact(
                unique_id=record.unique_id,
                gender_code=gender_code,
                identity=identity,
            )
        )

    game_data.close()
    game_data_file.close()
    del game_data
    del game_data_file
    del database_index
    del person_name_tables
    report(70, "활성 선수 신원 필드 확인 완료")

    report(84, "선수 필드와 해석 성공률 정리 중…")
    players: List[StandardPlayer] = []
    generated_count = 0
    original_name_count = 0
    nationality_count = 0
    ethnicity_code_count = 0
    gender_count = 0
    for fact in player_facts:
        unique_id = fact.unique_id
        profile = profiles.get(unique_id)
        official_name = official_names.get(unique_id, "")
        display_name, name_source, _, _ = (
            _select_person_original_name(official_name, profile, fact.identity)
        )
        is_generated = unique_id not in official_player_ids
        if is_generated:
            generated_count += 1
        if name_source != "unresolved":
            original_name_count += 1
        gender_code = fact.gender_code
        if gender_code is not None:
            gender_count += 1
        nationality_code = fact.identity.nationality_code if fact.identity else None
        nationality = ""
        if nationality_code is not None:
            if 0 <= nationality_code < len(nation_names):
                nationality = nation_names[nationality_code]
                if nationality:
                    nationality_count += 1
        ethnicity_code = fact.identity.ethnicity_code if fact.identity else None
        if profile and profile.ethnicity is not None:
            ethnicity_code = profile.ethnicity
        if ethnicity_code is not None:
            ethnicity_code_count += 1
        players.append(
            StandardPlayer(
                unique_id=str(unique_id),
                original_name=display_name,
                nationality=nationality,
                gender_code=gender_code,
                ethnicity_code=ethnicity_code,
                is_generated=is_generated,
            )
        )

    players.sort(key=lambda player: int(player.unique_id))
    # memory_pools.dat stores allocation counters, including slots that are no
    # longer live.  The serialized type tags are the authoritative current-save
    # count: in the reference save the pool counters retain 756 retired actual
    # players and 14 retired player/non-player objects that have no live record.
    # ``expected_player_count`` describes active player records only. Virtual
    # allocation/template slots are reported separately so JSON consumers do
    # not mistake them for failed active-player decodes.
    expected_player_count = actual_count + player_and_non_player_count
    decoded_count = len(players)
    unresolved_count = max(0, expected_player_count - original_name_count)
    field_coverage = {
        "unique_id": decoded_count,
        "is_generated": decoded_count,
        "original_name": original_name_count,
        "nationality": nationality_count,
        "gender_code": gender_count,
        "ethnicity_code": ethnicity_code_count,
    }
    report(88, "직접 추출 선수 {:,}명 검증 완료".format(decoded_count))
    return FMSavePlayerExtraction(
        players=tuple(players),
        expected_player_count=expected_player_count,
        decoded_player_count=decoded_count,
        decoded_actual_player_count=actual_count,
        decoded_player_and_non_player_count=player_and_non_player_count,
        decoded_virtual_player_count=virtual_count,
        unresolved_player_count=unresolved_count,
        generated_player_count=generated_count,
        field_coverage=field_coverage,
    )


def _decode_change_value(raw: bytes) -> object:
    if len(raw) < 2 or raw[0] != 1:
        return raw.hex()
    value_type = raw[1]
    payload = raw[2:]
    try:
        if value_type == 0x1A:
            if len(payload) < 4:
                raise ValueError
            size = struct.unpack_from("<I", payload, 0)[0]
            if size > MAX_STRING_SIZE or 4 + size > len(payload):
                raise ValueError
            return payload[4 : 4 + size].decode("utf-8")
        if value_type == 0x03:
            return bool(payload[0])
        if value_type == 0x11:
            return payload[0]
        if value_type == 0x12:
            return struct.unpack_from("<H", payload, 0)[0]
        if value_type in {0x0A, 0x20}:
            return struct.unpack_from("<I", payload, 0)[0]
        if value_type == 0x0F:
            first = struct.unpack_from("<I", payload, 0)[0]
            second = struct.unpack_from("<I", payload, 4)[0]
            return first if first == second else (first, second)
        if value_type == 0x00:
            return None
    except (IndexError, struct.error, UnicodeDecodeError, ValueError):
        pass
    return payload.hex()


def parse_person_changes(data: bytes) -> Iterator[PersonChange]:
    """person_db_changes.cmt의 독립적인 속성 변경 레코드를 순회한다."""
    header_size = len(TMC_PREFIX) + 6
    if not data.startswith(TMC_PREFIX) or len(data) < header_size:
        raise InvalidFMSaveError("person_db_changes.cmt의 TMC 헤더를 찾지 못했습니다.")
    database_version, expected_count = struct.unpack_from(
        "<HI", data, len(TMC_PREFIX)
    )
    if database_version <= 0:
        raise InvalidFMSaveError("person_db_changes.cmt의 DB 버전이 올바르지 않습니다.")
    actual_count = data.count(PERSON_CHANGE_SIGNATURE, header_size)
    if actual_count != expected_count:
        raise InvalidFMSaveError(
            "person_db_changes.cmt의 헤더 개수와 실제 변경 레코드 수가 다릅니다."
        )

    parsed_count = 0
    start = data.find(PERSON_CHANGE_SIGNATURE, header_size)
    while start >= 0:
        next_start = data.find(PERSON_CHANGE_SIGNATURE, start + len(PERSON_CHANGE_SIGNATURE))
        end = next_start if next_start >= 0 else len(data)
        record = data[start:end]

        unique_tag = record.find(b"inud\x01\x0f")
        property_tag = record.find(b"ytrp\x01\x02")
        new_value_tag = record.find(b"lvwn", property_tag + 6)
        if unique_tag >= 0 and property_tag >= 0 and new_value_tag >= 0:
            try:
                unique_id = struct.unpack_from("<I", record, unique_tag + 6)[0]
                raw_code = record[property_tag + 6 : new_value_tag]
                if len(raw_code) == 4 and raw_code.isascii():
                    property_code = raw_code[::-1].decode("ascii")
                    value = _decode_change_value(record[new_value_tag + 4 :])
                    yield PersonChange(
                        unique_id=unique_id,
                        property_code=property_code,
                        value=value,
                    )
                    parsed_count += 1
            except (struct.error, UnicodeDecodeError):
                pass
        start = next_start
    if parsed_count != expected_count:
        raise InvalidFMSaveError(
            "person_db_changes.cmt에서 해석하지 못한 변경 레코드가 있습니다."
        )


_PROFILE_STRING_PROPERTIES = {
    "Pfna": "first_name",
    "Psna": "surname",
    "Pfln": "full_name",
    "Pcna": "common_name",
    "PShN": "short_name",
}


def changed_person_name_unique_ids(
    changes: Iterable[PersonChange],
) -> FrozenSet[int]:
    """Return every UID with an explicit saved name-property change.

    Presence of the change record is authoritative: an empty string still
    represents a deliberate user/database override and must be preserved by
    save Koreanization.
    """
    return frozenset(
        change.unique_id
        for change in changes
        if change.property_code in _PROFILE_STRING_PROPERTIES
    )


def build_changed_person_profiles(
    changes: Iterator[PersonChange],
) -> List[ChangedPersonProfile]:
    profiles: Dict[int, ChangedPersonProfile] = {}
    for change in changes:
        attribute = _PROFILE_STRING_PROPERTIES.get(change.property_code)
        if attribute and isinstance(change.value, str):
            profile = profiles.setdefault(
                change.unique_id, ChangedPersonProfile(change.unique_id)
            )
            setattr(profile, attribute, change.value)
        elif (
            change.property_code == "Peth"
            and type(change.value) is int
            and change.value in ETHNICITY_NAMES
        ):
            profile = profiles.setdefault(
                change.unique_id, ChangedPersonProfile(change.unique_id)
            )
            profile.ethnicity = change.value
    return sorted(
        profiles.values(),
        key=lambda item: item.unique_id,
    )

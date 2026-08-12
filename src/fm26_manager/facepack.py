from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import BinaryIO, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple


ProgressCallback = Callable[[int, str], None]
FACEPACK_FORMAT_VERSION = 1
SUPPORTED_IMAGE_SUFFIXES = {".png"}


class FacepackError(Exception):
    pass


@dataclass(frozen=True)
class FaceAsset:
    path: Path
    relative_path: str
    digest: str
    gender_code: int
    category: str
    size: int


@dataclass(frozen=True)
class FaceCatalog:
    root: Path
    assets: Tuple[FaceAsset, ...]
    by_gender: Dict[int, Tuple[FaceAsset, ...]]
    by_gender_category: Dict[Tuple[int, str], Tuple[FaceAsset, ...]]
    duplicate_content_count: int
    cache_hits: int
    hashed_count: int


@dataclass(frozen=True)
class FaceAssignment:
    unique_id: str
    source: Path
    source_relative_path: str
    digest: str
    category: str
    gender_code: int
    size: int
    preserved: bool


@dataclass(frozen=True)
class FaceAssignmentPlan:
    assignments: Tuple[FaceAssignment, ...]
    target_count: int
    preserved_count: int
    newly_assigned_count: int
    duplicate_existing_reassigned_count: int
    invalid_existing_reassigned_count: int
    unassigned_count: int


@dataclass(frozen=True)
class FacepackBuildResult:
    output_directory: Path
    config_path: Path
    manifest_path: Path
    image_count: int
    output_size: int
    output_directory_preexisted: bool
    incremental: bool
    copied_image_count: int
    retained_image_count: int
    copied_size: int


@dataclass(frozen=True)
class ExistingFacepackEntry:
    unique_id: str
    output_name: str
    source_relative_path: str
    digest: str
    category: str
    gender_code: int
    output_size: int
    output_mtime_ns: int
    valid: bool


@dataclass(frozen=True)
class _FacepackFileSnapshot:
    name: str
    device: int
    inode: int
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class ExistingFacepack:
    output_directory: Path
    project_id: Optional[int]
    created_at: str
    entries: Tuple[ExistingFacepackEntry, ...]
    passthrough_unique_ids: Tuple[str, ...]
    passthrough_file_names: Tuple[str, ...]
    file_snapshots: Tuple[_FacepackFileSnapshot, ...]
    directory_device: int
    directory_inode: int
    directory_mtime_ns: int

    @property
    def valid_entries(self) -> Tuple[ExistingFacepackEntry, ...]:
        return tuple(entry for entry in self.entries if entry.valid)

    @property
    def reserved_assignments(self) -> Dict[str, str]:
        return {
            entry.unique_id: entry.digest
            for entry in self.entries
            if entry.valid
        }


def _normalized(value: object) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).strip().casefold()


def _sha256_handle(handle: BinaryIO) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return _sha256_handle(handle)


_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_CONFIG_NAME = "config.xml"
_MANIFEST_NAME = "facepack_manifest.json"


def _regular_file_snapshot(path: Path) -> _FacepackFileSnapshot:
    if path.is_symlink():
        raise FacepackError(
            "기존 페이스팩 안의 심볼릭 링크는 안전하게 갱신할 수 없습니다."
        )
    try:
        file_stat = path.stat()
    except OSError as exc:
        raise FacepackError(
            "기존 페이스팩 파일을 확인할 수 없습니다: {}".format(path.name)
        ) from exc
    if not stat.S_ISREG(file_stat.st_mode):
        raise FacepackError(
            "기존 페이스팩에는 일반 파일만 둘 수 있습니다: {}".format(path.name)
        )
    return _FacepackFileSnapshot(
        name=path.name,
        device=file_stat.st_dev,
        inode=file_stat.st_ino,
        size=file_stat.st_size,
        mtime_ns=file_stat.st_mtime_ns,
    )


def _safe_manifest_source(value: object) -> str:
    source = unicodedata.normalize("NFC", str(value or "").strip())
    path = Path(source)
    if (
        not source
        or path.is_absolute()
        or not path.parts
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise FacepackError("기존 페이스팩 manifest의 얼굴 원본 경로가 올바르지 않습니다.")
    return path.as_posix()


def _config_unique_ids(config_path: Path) -> Tuple[str, ...]:
    try:
        if config_path.stat().st_size > 64 * 1024 * 1024:
            raise FacepackError("기존 페이스팩 config.xml이 지나치게 큽니다.")
        root = ET.parse(config_path).getroot()
    except FacepackError:
        raise
    except (OSError, ET.ParseError) as exc:
        raise FacepackError("기존 페이스팩 config.xml을 읽을 수 없습니다.") from exc

    unique_ids: List[str] = []
    for record in root.findall("./list/record"):
        source = str(record.attrib.get("from") or "")
        target = str(record.attrib.get("to") or "")
        if not source.startswith("r-"):
            raise FacepackError("기존 페이스팩 config.xml 형식이 올바르지 않습니다.")
        unique_id = source[2:]
        if not unique_id.isdigit() or target != (
            "graphics/pictures/person/r-{}/portrait".format(unique_id)
        ):
            raise FacepackError("기존 페이스팩 config.xml 형식이 올바르지 않습니다.")
        unique_ids.append(unique_id)
    if len(unique_ids) != len(set(unique_ids)):
        raise FacepackError("기존 페이스팩 config.xml에 중복 고유번호가 있습니다.")
    return tuple(unique_ids)


def load_existing_facepack(
    output_directory: Path,
    *,
    expected_project_id: Optional[int] = None,
) -> Optional[ExistingFacepack]:
    """Validate and snapshot an app-created facepack for incremental updates.

    Empty or absent directories are first-build destinations and return ``None``.
    A non-empty directory is accepted only when its manifest and FM config agree.
    Legacy manifests without cached output stat data are accepted after structural
    and regular-file checks. Any existing non-empty managed portrait is a lock:
    user replacements and duplicate portraits are adopted as-is, never repaired.
    """
    raw_output = Path(output_directory).expanduser().absolute()
    if raw_output.is_symlink():
        raise FacepackError("심볼릭 링크는 페이스팩 출력 폴더로 사용할 수 없습니다.")
    output = raw_output.resolve(strict=False)
    if not output.exists():
        return None
    if not output.is_dir():
        raise FacepackError("페이스팩 출력 위치가 폴더가 아닙니다.")
    try:
        children = sorted(output.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        raise FacepackError("선택한 출력 폴더를 확인할 수 없습니다.") from exc
    if not children:
        return None

    config_path = output / _CONFIG_NAME
    manifest_path = output / _MANIFEST_NAME
    if not config_path.is_file() or not manifest_path.is_file():
        raise FacepackError(
            "선택한 폴더가 비어 있지 않습니다. 기존 앱 페이스팩을 갱신하려면 "
            "config.xml과 facepack_manifest.json이 모두 있어야 합니다."
        )
    _regular_file_snapshot(config_path)
    _regular_file_snapshot(manifest_path)
    try:
        if manifest_path.stat().st_size > 64 * 1024 * 1024:
            raise FacepackError("기존 페이스팩 manifest가 지나치게 큽니다.")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FacepackError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FacepackError("기존 페이스팩 manifest를 읽을 수 없습니다.") from exc
    if not isinstance(manifest, dict) or manifest.get("format_version") != (
        FACEPACK_FORMAT_VERSION
    ):
        raise FacepackError("지원하지 않는 기존 페이스팩 manifest 형식입니다.")

    stored_project_id: Optional[int] = None
    if manifest.get("project_id") is not None:
        try:
            stored_project_id = int(manifest["project_id"])
        except (TypeError, ValueError) as exc:
            raise FacepackError("기존 페이스팩의 프로젝트 정보가 올바르지 않습니다.") from exc
        if expected_project_id is not None and stored_project_id != expected_project_id:
            raise FacepackError(
                "선택한 페이스팩은 다른 작업 프로젝트에서 만든 폴더입니다."
            )

    raw_assignments = manifest.get("assignments")
    if not isinstance(raw_assignments, list) or not raw_assignments:
        raise FacepackError("기존 페이스팩 manifest에 얼굴 배정이 없습니다.")
    if len(raw_assignments) > 1_000_000:
        raise FacepackError("기존 페이스팩 manifest의 배정 수가 지나치게 많습니다.")

    entries: List[ExistingFacepackEntry] = []
    seen_ids: Set[str] = set()
    declared_outputs: Set[str] = set()
    for raw_entry in raw_assignments:
        if not isinstance(raw_entry, dict):
            raise FacepackError("기존 페이스팩 manifest의 배정 형식이 올바르지 않습니다.")
        unique_id = str(raw_entry.get("unique_id") or "").strip()
        output_name = str(raw_entry.get("output") or "").strip()
        digest = str(raw_entry.get("sha256") or "").strip().lower()
        if (
            not unique_id.isdigit()
            or output_name != "r-{}.png".format(unique_id)
            or not _SHA256_PATTERN.fullmatch(digest)
        ):
            raise FacepackError("기존 페이스팩 manifest의 배정 형식이 올바르지 않습니다.")
        if unique_id in seen_ids:
            raise FacepackError("기존 페이스팩 manifest에 중복 고유번호가 있습니다.")
        seen_ids.add(unique_id)
        declared_outputs.add(output_name)
        source = _safe_manifest_source(raw_entry.get("source"))
        category = unicodedata.normalize(
            "NFC", str(raw_entry.get("category") or "").strip()
        )
        try:
            gender_code = int(raw_entry.get("gender_code"))
        except (TypeError, ValueError) as exc:
            raise FacepackError("기존 페이스팩의 성별 정보가 올바르지 않습니다.") from exc
        if gender_code not in {0, 1}:
            raise FacepackError("기존 페이스팩의 성별 정보가 올바르지 않습니다.")

        image_path = output / output_name
        valid = False
        output_size = 0
        output_mtime_ns = 0
        if image_path.exists() or image_path.is_symlink():
            image_snapshot = _regular_file_snapshot(image_path)
            output_size = image_snapshot.size
            output_mtime_ns = image_snapshot.mtime_ns
            if output_size <= 0:
                raise FacepackError(
                    "기존 잠금 얼굴 이미지가 비어 있습니다: {}".format(
                        output_name
                    )
                )
            has_cached_stat = (
                raw_entry.get("output_size") is not None
                and raw_entry.get("output_mtime_ns") is not None
            )
            if not has_cached_stat:
                # v1 facepacks created before incremental updates already contain
                # the app's SHA-256 manifest, but no output-file stat cache. Trust
                # the regular non-empty file for this one migration so thousands
                # of preserved images are not reread merely to enable the feature.
                valid = True
            else:
                try:
                    cached_size = int(raw_entry.get("output_size"))
                    cached_mtime_ns = int(raw_entry.get("output_mtime_ns"))
                except (TypeError, ValueError):
                    cached_size = -1
                    cached_mtime_ns = -1
            if has_cached_stat and (
                cached_size == output_size
                and cached_mtime_ns == output_mtime_ns
            ):
                valid = True
            elif has_cached_stat:
                try:
                    # A user may have deliberately replaced an already assigned
                    # portrait. Treat the visible file as authoritative: update
                    # its digest metadata but never restore or reassign it.
                    digest = _sha256_file(image_path)
                    valid = True
                except OSError as exc:
                    raise FacepackError(
                        "기존 페이스팩 이미지를 읽을 수 없습니다: {}".format(
                            output_name
                        )
                    ) from exc
        if not valid:
            raise FacepackError(
                "기존 잠금 얼굴 이미지가 없습니다: {}. 기존 파일을 복원한 뒤 "
                "다시 시도해 주세요.".format(output_name)
            )
        entries.append(
            ExistingFacepackEntry(
                unique_id=unique_id,
                output_name=output_name,
                source_relative_path=source,
                digest=digest,
                category=category,
                gender_code=gender_code,
                output_size=output_size,
                output_mtime_ns=output_mtime_ns,
                valid=valid,
            )
        )

    config_ids = _config_unique_ids(config_path)
    config_id_set = set(config_ids)
    if not seen_ids.issubset(config_id_set):
        raise FacepackError(
            "기존 페이스팩의 manifest 선수가 config.xml에서 빠져 있습니다."
        )

    # A user may add official-player faces to an app-created generated-player
    # pack by putting r-UID.png beside it and adding the mapping to config.xml.
    # Those files have no source-catalog metadata in our manifest, so keep them
    # as opaque pass-through entries instead of deleting or reassigning them.
    passthrough_unique_ids = tuple(
        unique_id for unique_id in config_ids if unique_id not in seen_ids
    )
    passthrough_outputs = {
        "r-{}.png".format(unique_id) for unique_id in passthrough_unique_ids
    }
    for output_name in sorted(passthrough_outputs):
        snapshot = _regular_file_snapshot(output / output_name)
        if snapshot.size <= 0:
            raise FacepackError(
                "config.xml에만 등록된 기존 얼굴 이미지가 비어 있습니다: {}".format(
                    output_name
                )
            )

    allowed_names = (
        declared_outputs
        | passthrough_outputs
        | {_CONFIG_NAME, _MANIFEST_NAME}
    )
    file_snapshots: List[_FacepackFileSnapshot] = []
    passthrough_file_names: List[str] = []
    for child in children:
        if child.name not in allowed_names:
            if re.fullmatch(r"r-\d+\.png", child.name):
                raise FacepackError(
                    "config.xml에 등록되지 않은 얼굴 이미지가 있습니다: {}".format(
                        child.name
                    )
                )
            passthrough_file_names.append(child.name)
        file_snapshots.append(_regular_file_snapshot(child))

    directory_stat = output.stat()
    return ExistingFacepack(
        output_directory=output,
        project_id=stored_project_id,
        created_at=str(manifest.get("created_at") or "").strip(),
        entries=tuple(entries),
        passthrough_unique_ids=passthrough_unique_ids,
        passthrough_file_names=tuple(passthrough_file_names),
        file_snapshots=tuple(file_snapshots),
        directory_device=directory_stat.st_dev,
        directory_inode=directory_stat.st_ino,
        directory_mtime_ns=directory_stat.st_mtime_ns,
    )


def _require_existing_facepack_unchanged(existing: ExistingFacepack) -> None:
    output = existing.output_directory
    if output.is_symlink() or not output.is_dir():
        raise FacepackError("처리 중 기존 페이스팩 폴더가 변경되었습니다.")
    directory_stat = output.stat()
    if (
        directory_stat.st_dev != existing.directory_device
        or directory_stat.st_ino != existing.directory_inode
        or directory_stat.st_mtime_ns != existing.directory_mtime_ns
    ):
        raise FacepackError("처리 중 기존 페이스팩 폴더가 변경되었습니다.")
    try:
        current = tuple(
            _regular_file_snapshot(path)
            for path in sorted(output.iterdir(), key=lambda path: path.name)
        )
    except OSError as exc:
        raise FacepackError("처리 중 기존 페이스팩 폴더를 확인할 수 없습니다.") from exc
    if current != existing.file_snapshots:
        raise FacepackError("처리 중 기존 페이스팩 파일이 변경되었습니다.")


@contextmanager
def _open_regular_face_source(
    root: Path,
    relative_path: str,
) -> Iterator[Tuple[BinaryIO, os.stat_result]]:
    """Open a catalog file beneath ``root`` without following any symlink.

    Each path component is opened relative to an already verified directory
    descriptor. A source replaced after cataloging therefore cannot redirect a
    facepack copy outside the user's faces library.
    """
    relative = Path(relative_path)
    if (
        relative.is_absolute()
        or not relative.parts
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise OSError("invalid face source path")
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | no_follow
    directory_fd: Optional[int] = os.open(root, directory_flags)
    file_fd: Optional[int] = None
    try:
        for component in relative.parts[:-1]:
            next_fd = os.open(component, directory_flags, dir_fd=directory_fd)
            next_stat = os.fstat(next_fd)
            if not stat.S_ISDIR(next_stat.st_mode):
                os.close(next_fd)
                raise OSError("face source parent is not a directory")
            os.close(directory_fd)
            directory_fd = next_fd
        file_fd = os.open(
            relative.parts[-1],
            os.O_RDONLY | no_follow,
            dir_fd=directory_fd,
        )
        file_stat = os.fstat(file_fd)
        if not stat.S_ISREG(file_stat.st_mode):
            raise OSError("face source is not a regular file")
        with os.fdopen(file_fd, "rb") as handle:
            file_fd = None
            yield handle, file_stat
    finally:
        if file_fd is not None:
            os.close(file_fd)
        if directory_fd is not None:
            os.close(directory_fd)


def _is_player_face_path(root: Path, path: Path) -> bool:
    if path.is_symlink():
        return False
    try:
        resolved = path.resolve(strict=True)
        relative = resolved.relative_to(root)
    except (OSError, ValueError):
        return False
    if not relative.parts or relative.parts[0].casefold() == "staff":
        return False
    # One source image is known to have lost only the dot before ``png``.
    return (
        resolved.suffix.casefold() in SUPPORTED_IMAGE_SUFFIXES
        or resolved.name.casefold().endswith("png")
    )


def _asset_gender_and_category(relative_path: Path) -> Tuple[int, str]:
    parts = relative_path.parts
    if parts[0].casefold() == "wf":
        return 1, parts[1] if len(parts) > 2 else "WF"
    return 0, parts[0]


def _iter_face_paths(root: Path) -> List[Path]:
    paths: List[Path] = []
    for current, directories, files in os.walk(root):
        directories[:] = sorted(
            directory
            for directory in directories
            if not directory.startswith(".") and directory.casefold() != "staff"
        )
        current_path = Path(current)
        for name in sorted(files):
            if name.startswith("."):
                continue
            path = current_path / name
            if _is_player_face_path(root, path):
                paths.append(path)
    return paths


def load_face_catalog(
    root: Path,
    cache_path: Path,
    progress: Optional[ProgressCallback] = None,
) -> FaceCatalog:
    """Index and content-deduplicate an external face library.

    Content hashes are cached by source root, relative path, size and nanosecond
    mtime. The 7 GB source library is therefore read in full only on its first run
    or when files change.
    """
    report = progress or (lambda percent, message: None)
    root = Path(root).expanduser().resolve()
    if not root.is_dir():
        raise FacepackError("선택한 faces 폴더를 찾을 수 없습니다.")
    paths = _iter_face_paths(root)
    if not paths:
        raise FacepackError("faces 폴더에서 선수용 PNG 이미지를 찾지 못했습니다.")

    cache_path = Path(cache_path).expanduser()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    root_key = unicodedata.normalize("NFC", str(root))
    connection: Optional[sqlite3.Connection] = None
    try:
        connection = sqlite3.connect(str(cache_path))
        connection.execute(
            "CREATE TABLE IF NOT EXISTS face_asset_hashes ("
            "root_path TEXT NOT NULL, relative_path TEXT NOT NULL, "
            "file_size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, "
            "sha256 TEXT NOT NULL, PRIMARY KEY(root_path, relative_path))"
        )
        cached = {
            row[0]: (int(row[1]), int(row[2]), str(row[3]))
            for row in connection.execute(
                "SELECT relative_path, file_size, mtime_ns, sha256 "
                "FROM face_asset_hashes WHERE root_path = ?",
                (root_key,),
            )
        }
    except sqlite3.DatabaseError as exc:
        if connection is not None:
            connection.close()
        raise FacepackError("얼굴 이미지 해시 캐시를 읽을 수 없습니다.") from exc

    report(3, "얼굴 이미지 {:,}장 확인 중…".format(len(paths)))
    assets: List[FaceAsset] = []
    seen_digests: Set[str] = set()
    changed_rows: List[Tuple[str, str, int, int, str]] = []
    duplicate_count = 0
    cache_hits = 0
    hashed_count = 0
    try:
        for index, path in enumerate(paths, 1):
            relative = unicodedata.normalize("NFC", path.relative_to(root).as_posix())
            with _open_regular_face_source(root, relative) as (handle, file_stat):
                cached_value = cached.get(relative)
                if cached_value and cached_value[:2] == (
                    file_stat.st_size,
                    file_stat.st_mtime_ns,
                ):
                    digest = cached_value[2]
                    cache_hits += 1
                else:
                    digest = _sha256_handle(handle)
                    hashed_count += 1
                    changed_rows.append(
                        (
                            root_key,
                            relative,
                            file_stat.st_size,
                            file_stat.st_mtime_ns,
                            digest,
                        )
                    )
                    if len(changed_rows) >= 1000:
                        connection.executemany(
                            "INSERT INTO face_asset_hashes(root_path, relative_path, file_size, "
                            "mtime_ns, sha256) VALUES (?, ?, ?, ?, ?) "
                            "ON CONFLICT(root_path, relative_path) DO UPDATE SET "
                            "file_size=excluded.file_size, mtime_ns=excluded.mtime_ns, "
                            "sha256=excluded.sha256",
                            changed_rows,
                        )
                        connection.commit()
                        changed_rows.clear()
            if digest in seen_digests:
                duplicate_count += 1
                continue
            seen_digests.add(digest)
            gender_code, category = _asset_gender_and_category(Path(relative))
            assets.append(
                FaceAsset(
                    path=path,
                    relative_path=relative,
                    digest=digest,
                    gender_code=gender_code,
                    category=category,
                    size=file_stat.st_size,
                )
            )
            if index == len(paths) or index % 1000 == 0:
                report(
                    3 + int(index * 27 / len(paths)),
                    "얼굴 이미지 색인 중… {:,}/{:,}".format(index, len(paths)),
                )
        if changed_rows:
            connection.executemany(
                "INSERT INTO face_asset_hashes(root_path, relative_path, file_size, "
                "mtime_ns, sha256) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(root_path, relative_path) DO UPDATE SET "
                "file_size=excluded.file_size, mtime_ns=excluded.mtime_ns, "
                "sha256=excluded.sha256",
                changed_rows,
            )
            connection.commit()
    except (OSError, sqlite3.DatabaseError) as exc:
        raise FacepackError("얼굴 이미지 카탈로그를 만드는 중 오류가 발생했습니다.") from exc
    finally:
        connection.close()

    report(
        30,
        "얼굴 이미지 색인 완료: 고유 이미지 {:,}장".format(len(assets)),
    )

    by_gender_lists: Dict[int, List[FaceAsset]] = {0: [], 1: []}
    by_category_lists: Dict[Tuple[int, str], List[FaceAsset]] = {}
    for asset in assets:
        by_gender_lists.setdefault(asset.gender_code, []).append(asset)
        by_category_lists.setdefault((asset.gender_code, asset.category), []).append(asset)
    return FaceCatalog(
        root=root,
        assets=tuple(assets),
        by_gender={key: tuple(value) for key, value in by_gender_lists.items()},
        by_gender_category={
            key: tuple(value) for key, value in by_category_lists.items()
        },
        duplicate_content_count=duplicate_count,
        cache_hits=cache_hits,
        hashed_count=hashed_count,
    )


_DIRECT_NATION_CATEGORY = {
    "albania": "Albania",
    "armenia": "Armenian",
    "azerbaijan": "Azerbaijan",
    "china pr": "China",
    "china": "China",
    "france": "France",
    "hungary": "Hungary",
    "iceland": "Iceland",
    "indonesia": "Indonesia",
    "iran": "Iran",
    "republic of ireland": "Ireland",
    "ireland": "Ireland",
    "israel": "Israel",
    "italy": "Italia",
    "japan": "Japan",
    "south korea": "Korea",
    "korea republic": "Korea",
    "korea": "Korea",
    "malaysia": "Malaysia",
    "mongolia": "Mongolia",
    "netherlands": "Netherlands",
    "poland": "Poland",
    "portugal": "Portugal",
    "romania": "Romania",
    "singapore": "Singapore",
    "spain": "Spain",
    "tajikistan": "Tajikistan",
    "turkey": "Turkish",
    "türkiye": "Turkish",
    "uzbekistan": "Uzbekistan",
    "vietnam": "Vietnam",
}

_CATEGORY_NATION_GROUPS = {
    "Anglosphere": {
        "england", "scotland", "wales", "northern ireland", "australia",
        "new zealand", "canada", "united states", "usa",
    },
    "Scandinavian": {"denmark", "norway", "sweden"},
    "Finstonia": {"finland", "estonia"},
    "Baltics": {"latvia", "lithuania"},
    "CentralEurope": {"germany", "austria", "switzerland", "belgium", "luxembourg"},
    "WestSlavic": {"czechia", "czech republic", "slovakia", "slovenia"},
    "EastSlavic": {"russia", "ukraine", "belarus"},
    "WestBalkan": {"croatia", "bosnia and herzegovina", "serbia", "montenegro"},
    "EastBalkan": {"bulgaria", "north macedonia", "moldova"},
    "AlbanianGreek": {"greece", "kosovo"},
    "Maghreb": {"morocco", "algeria", "tunisia", "libya"},
    "Mashriq": {"egypt", "jordan", "lebanon", "syria", "palestine", "iraq"},
    "ArabGulf": {"saudi arabia", "qatar", "bahrain", "kuwait", "oman", "united arab emirates", "uae", "yemen"},
    "HornOfAfrica": {"ethiopia", "eritrea", "somalia", "djibouti"},
    "EastAfrica": {"kenya", "uganda", "tanzania", "rwanda", "burundi"},
    "WestAfrica": {"nigeria", "ghana", "ivory coast", "côte d'ivoire", "senegal", "gambia", "guinea", "guinea-bissau", "sierra leone", "liberia"},
    "SahelianAfrica": {"mali", "niger", "burkina faso", "chad", "mauritania", "sudan"},
    "CentralAfrica": {"cameroon", "central african republic", "dr congo", "congo", "equatorial guinea", "gabon"},
    "SouthernAfrica": {"south africa", "zimbabwe", "zambia", "botswana", "namibia", "angola", "mozambique", "malawi", "lesotho", "eswatini"},
    "SouthAsia": {"india", "pakistan", "bangladesh", "sri lanka", "nepal", "bhutan", "maldives", "afghanistan"},
    "MainlandSEA": {"thailand", "cambodia", "laos", "myanmar"},
    "Filipino": {"philippines"},
    "PacificIslanders": {"fiji", "samoa", "tonga", "vanuatu", "solomon islands", "papua new guinea"},
    "Mestizo": {"mexico", "guatemala", "honduras", "el salvador", "nicaragua", "costa rica", "panama", "colombia", "venezuela", "ecuador", "peru", "bolivia"},
    "SouthConeSA": {"argentina", "uruguay", "chile", "paraguay"},
    "BrazilMixed": {"brazil"},
    "Afrocaribbean": {"jamaica", "trinidad and tobago", "barbados", "haiti", "dominican republic", "cuba", "curaçao", "curacao"},
}

_FEMALE_CATEGORY_ALIASES = {
    "Anglosphere": "England",
    "Scandinavian": "Sweden",
    "Finstonia": "WestSlavic",
    "CentralEurope": "Germany",
    "Italia": "Italy",
    "Turkish": "Middle-East",
    "ArabGulf": "Middle-East",
    "Mashriq": "Middle-East",
    "Filipino": "Philippines",
    "PacificIslanders": "Polynesia",
    "Mestizo": "Mexico",
}

_ETHNICITY_FALLBACKS = {
    0: ("Anglosphere", "CentralEurope", "Scandinavian"),
    1: ("Spain", "Portugal", "Italia", "Mestizo"),
    2: ("Maghreb", "Mashriq", "ArabGulf"),
    3: ("WestAfrica", "CentralAfrica", "Afrocaribbean"),
    4: ("SouthAsia", "CentralAsian"),
    5: ("MainlandSEA", "Indonesia", "Malaysia"),
    6: ("PacificIslanders",),
    7: ("IndigenousSA", "Mestizo"),
    8: ("PacificIslanders",),
    9: ("MixedRace", "BrazilMixed"),
    10: ("Korea", "Japan", "China"),
}


def preferred_face_categories(player: Mapping[str, object], gender_code: int) -> Tuple[str, ...]:
    nationality = _normalized(player.get("nationality"))
    categories: List[str] = []
    direct = _DIRECT_NATION_CATEGORY.get(nationality)
    if direct:
        categories.append(direct)
    for category, nations in _CATEGORY_NATION_GROUPS.items():
        if nationality in nations:
            categories.append(category)
            break
    try:
        ethnicity_code = int(player.get("ethnicity_code"))
    except (TypeError, ValueError):
        ethnicity_code = -1
    categories.extend(_ETHNICITY_FALLBACKS.get(ethnicity_code, ()))
    if gender_code == 1:
        categories = [_FEMALE_CATEGORY_ALIASES.get(category, category) for category in categories]
    result: List[str] = []
    for category in categories:
        if category not in result:
            result.append(category)
    return tuple(result)


def _resolve_existing_face(
    value: object,
    catalog: FaceCatalog,
    assets_by_path: Mapping[str, FaceAsset],
) -> Optional[FaceAsset]:
    """Resolve an old assignment only when it belongs to this exact catalog."""
    text = str(value or "").strip()
    if not text:
        return None
    supplied = Path(text).expanduser()
    candidates = [supplied] if supplied.is_absolute() else [catalog.root / supplied]
    if not supplied.is_absolute() and supplied.parts and supplied.parts[0] == catalog.root.name:
        candidates.append(catalog.root.parent / supplied)
    for candidate in candidates:
        try:
            # Canonicalize directory aliases such as macOS /var -> /private/var,
            # but deliberately do not resolve the final image component.
            absolute = candidate.parent.resolve(strict=True) / candidate.name
            relative = absolute.relative_to(catalog.root).as_posix()
        except (OSError, ValueError):
            continue
        asset = assets_by_path.get(unicodedata.normalize("NFC", relative))
        if asset is not None:
            return asset
    return None


def _gender_code(player: Mapping[str, object]) -> int:
    try:
        gender_code = int(player.get("gender_code"))
    except (TypeError, ValueError):
        gender_code = -1
    if gender_code not in {0, 1}:
        raise FacepackError(
            "성별 코드가 없는 생성선수가 있어 얼굴을 안전하게 배정할 수 없습니다."
        )
    return gender_code


def _stable_start(unique_id: str, pool_name: str, pool_size: int) -> int:
    payload = "fm26-face-v{}:{}:{}".format(
        FACEPACK_FORMAT_VERSION, unique_id, pool_name
    ).encode("utf-8")
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big") % pool_size


def _pick_unused(
    pool: Sequence[FaceAsset], unique_id: str, pool_name: str, used: Set[str]
) -> Optional[FaceAsset]:
    if not pool:
        return None
    start = _stable_start(unique_id, pool_name, len(pool))
    for step in range(len(pool)):
        candidate = pool[(start + step) % len(pool)]
        if candidate.digest not in used:
            return candidate
    return None


def assign_faces(
    players: Iterable[Mapping[str, object]],
    catalog: FaceCatalog,
    *,
    reserved_assignments: Optional[Mapping[str, str]] = None,
) -> FaceAssignmentPlan:
    # Database-backed callers always provide ``original_name``.  Keep accepting
    # older internal/test mappings that predate that field, but an explicitly
    # blank name is unresolved and must never receive or preserve a face.
    targets = [
        player
        for player in players
        if player.get("is_generated") in {1, True}
        and (
            "original_name" not in player
            or bool(str(player.get("original_name") or "").strip())
        )
    ]
    invalid_ids = [
        str(player.get("unique_id") or "").strip()
        for player in targets
        if not str(player.get("unique_id") or "").strip().isdigit()
    ]
    if invalid_ids:
        raise FacepackError(
            "숫자가 아닌 생성선수 고유번호가 있어 얼굴을 안전하게 배정할 수 없습니다."
        )
    targets.sort(key=lambda player: int(str(player.get("unique_id")).strip()))
    target_ids = [str(player.get("unique_id") or "").strip() for player in targets]
    if len(target_ids) != len(set(target_ids)):
        raise FacepackError("생성선수 목록에 중복 고유번호가 있습니다.")
    gender_by_uid = {
        str(player.get("unique_id") or "").strip(): _gender_code(player)
        for player in targets
    }
    reserved_digests: Set[str] = set()
    for raw_unique_id, raw_digest in (reserved_assignments or {}).items():
        unique_id = str(raw_unique_id or "").strip()
        digest = str(raw_digest or "").strip().lower()
        if not unique_id.isdigit() or not _SHA256_PATTERN.fullmatch(digest):
            raise FacepackError("기존 페이스팩의 예약 얼굴 배정이 올바르지 않습니다.")
        reserved_digests.add(digest)
    used: Set[str] = set(reserved_digests)
    asset_by_path = {asset.relative_path: asset for asset in catalog.assets}
    assignment_by_uid: Dict[str, FaceAssignment] = {}
    duplicate_existing = 0
    invalid_existing = 0

    # A non-empty stored assignment is a user-visible lock. Preserve it even if
    # its gender or content duplicates another locked player; only brand-new
    # assignments must satisfy the catalog and uniqueness rules.
    for player in targets:
        unique_id = str(player.get("unique_id") or "").strip()
        existing_text = str(player.get("face_image") or "").strip()
        if not existing_text:
            continue
        asset = _resolve_existing_face(existing_text, catalog, asset_by_path)
        if asset is None:
            raise FacepackError(
                "고유번호 {}의 기존 얼굴은 잠금 상태지만 원본 faces에서 찾을 수 "
                "없습니다. 기존 페이스팩 폴더를 선택하면 원본 없이 그대로 "
                "유지할 수 있습니다.".format(unique_id)
            )
        used.add(asset.digest)
        assignment_by_uid[unique_id] = FaceAssignment(
            unique_id=unique_id,
            source=asset.path,
            source_relative_path=asset.relative_path,
            digest=asset.digest,
            category=asset.category,
            gender_code=gender_by_uid[unique_id],
            size=asset.size,
            preserved=True,
        )

    for player in targets:
        unique_id = str(player.get("unique_id") or "").strip()
        if unique_id in assignment_by_uid:
            continue
        gender_code = gender_by_uid[unique_id]
        selected: Optional[FaceAsset] = None
        for category in preferred_face_categories(player, gender_code):
            pool = catalog.by_gender_category.get((gender_code, category), ())
            selected = _pick_unused(pool, unique_id, category, used)
            if selected is not None:
                break
        if selected is None:
            selected = _pick_unused(
                catalog.by_gender.get(gender_code, ()),
                unique_id,
                "all-female" if gender_code else "all-male",
                used,
            )
        if selected is None:
            continue
        used.add(selected.digest)
        assignment_by_uid[unique_id] = FaceAssignment(
            unique_id=unique_id,
            source=selected.path,
            source_relative_path=selected.relative_path,
            digest=selected.digest,
            category=selected.category,
            gender_code=gender_code,
            size=selected.size,
            preserved=False,
        )

    assignments = tuple(
        assignment_by_uid[unique_id]
        for unique_id in sorted(assignment_by_uid, key=lambda value: int(value))
    )
    preserved_count = sum(1 for assignment in assignments if assignment.preserved)
    return FaceAssignmentPlan(
        assignments=assignments,
        target_count=len(targets),
        preserved_count=preserved_count,
        newly_assigned_count=len(assignments) - preserved_count,
        duplicate_existing_reassigned_count=duplicate_existing,
        invalid_existing_reassigned_count=invalid_existing,
        unassigned_count=len(targets) - len(assignments),
    )


def _config_xml(unique_ids: Sequence[str]) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<record>",
        '  <boolean id="preload" value="false"/>',
        '  <boolean id="amap" value="false"/>',
        '  <list id="maps">',
    ]
    for unique_id in unique_ids:
        graphic_id = "r-{}".format(unique_id)
        lines.append(
            '    <record from="{0}" to="graphics/pictures/person/{0}/portrait"/>'.format(
                graphic_id
            )
        )
    lines.extend(("  </list>", "</record>", ""))
    return "\n".join(lines)


def _reserve_absent_directory_path(parent: Path, prefix: str) -> Path:
    reserved = Path(tempfile.mkdtemp(prefix=prefix, dir=str(parent)))
    reserved.rmdir()
    return reserved


def _copy_face_assignment(
    assignment: FaceAssignment,
    destination: Path,
    source_root: Path,
) -> int:
    try:
        with _open_regular_face_source(
            source_root,
            assignment.source_relative_path,
        ) as (source_handle, _source_stat), destination.open("xb") as target_handle:
            shutil.copyfileobj(
                source_handle,
                target_handle,
                length=1024 * 1024,
            )
    except OSError as exc:
        raise FacepackError(
            "원본 얼굴 이미지를 안전하게 복사할 수 없습니다: {}".format(
                assignment.source_relative_path
            )
        ) from exc
    if _sha256_file(destination) != assignment.digest:
        raise FacepackError(
            "복사 중 원본 얼굴 이미지가 변경되었습니다: {}".format(
                assignment.source
            )
        )
    return destination.stat().st_size


def build_facepack(
    plan: FaceAssignmentPlan,
    output_directory: Path,
    source_root: Path,
    progress: Optional[ProgressCallback] = None,
    *,
    project_id: Optional[int] = None,
    existing_facepack: Optional[ExistingFacepack] = None,
    post_publish: Optional[Callable[[], None]] = None,
) -> FacepackBuildResult:
    """Create or incrementally update a complete facepack.

    For an app-created non-empty destination, every existing portrait is hard-linked
    into a staged replacement on the same filesystem. Only new faces are copied
    from the source catalog. The old directory remains as a rollback
    backup until ``post_publish`` (the SQLite commit in the service layer) succeeds.
    """
    report = progress or (lambda percent, message: None)
    raw_output_directory = Path(output_directory).expanduser().absolute()
    if raw_output_directory.is_symlink():
        raise FacepackError("심볼릭 링크는 페이스팩 출력 폴더로 사용할 수 없습니다.")
    output_directory = raw_output_directory.resolve(strict=False)
    try:
        source_root = Path(source_root).expanduser().resolve(strict=True)
    except OSError as exc:
        raise FacepackError("원본 faces 폴더를 확인할 수 없습니다.") from exc
    if not source_root.is_dir():
        raise FacepackError("원본 faces 경로가 폴더가 아닙니다.")
    if output_directory.is_relative_to(source_root) or source_root.is_relative_to(
        output_directory
    ):
        raise FacepackError(
            "페이스팩 출력 폴더는 원본 faces 폴더의 내부나 상위 폴더로 선택할 수 없습니다."
        )
    output_directory_preexisted = output_directory.exists()
    empty_output_snapshot: Optional[Tuple[int, int, int]] = None
    if output_directory_preexisted:
        if not output_directory.is_dir():
            raise FacepackError("페이스팩 출력 위치가 폴더가 아닙니다.")
    if existing_facepack is not None:
        if existing_facepack.output_directory != output_directory:
            raise FacepackError("기존 페이스팩 검사 결과와 출력 폴더가 다릅니다.")
        if (
            project_id is not None
            and existing_facepack.project_id is not None
            and existing_facepack.project_id != project_id
        ):
            raise FacepackError("선택한 페이스팩은 다른 작업 프로젝트에서 만든 폴더입니다.")
        _require_existing_facepack_unchanged(existing_facepack)
    else:
        existing_facepack = load_existing_facepack(
            output_directory,
            expected_project_id=project_id,
        )
    if output_directory_preexisted and existing_facepack is None:
        try:
            if next(output_directory.iterdir(), None) is not None:
                raise FacepackError(
                    "선택한 폴더가 비어 있지만 기존 페이스팩으로 확인되지 않았습니다."
                )
            output_stat = output_directory.stat()
            empty_output_snapshot = (
                output_stat.st_dev,
                output_stat.st_ino,
                output_stat.st_mtime_ns,
            )
        except OSError as exc:
            raise FacepackError("선택한 출력 폴더를 확인할 수 없습니다.") from exc
    if not plan.assignments and existing_facepack is None:
        raise FacepackError("출력할 얼굴 배정이 없습니다.")

    existing_by_uid = {
        entry.unique_id: entry
        for entry in (
            existing_facepack.valid_entries if existing_facepack is not None else ()
        )
    }
    plan_by_uid = {assignment.unique_id: assignment for assignment in plan.assignments}
    passthrough_unique_ids = (
        existing_facepack.passthrough_unique_ids
        if existing_facepack is not None
        else ()
    )
    conflicting_passthrough_ids = set(passthrough_unique_ids) & set(plan_by_uid)
    if conflicting_passthrough_ids:
        raise FacepackError(
            "config.xml에 직접 추가한 얼굴이 생성선수 배정과 겹칩니다: {}".format(
                ", ".join(sorted(conflicting_passthrough_ids, key=int)[:5])
            )
        )
    copy_assignments = tuple(
        assignment
        for assignment in plan.assignments
        if assignment.unique_id not in existing_by_uid
    )

    output_directory.parent.mkdir(parents=True, exist_ok=True)
    required_size = sum(assignment.size for assignment in copy_assignments)
    free_size = shutil.disk_usage(output_directory.parent).free
    if free_size < required_size + 64 * 1024 * 1024:
        raise FacepackError(
            "페이스팩을 만들 디스크 공간이 부족합니다. 약 {:.1f} GB가 필요합니다.".format(
                required_size / (1024 ** 3)
            )
        )

    staging = Path(
        tempfile.mkdtemp(
            prefix=".{}-".format(output_directory.name),
            dir=str(output_directory.parent),
        )
    )
    copied_size = 0
    backup: Optional[Path] = None
    try:
        if existing_facepack is not None:
            _require_existing_facepack_unchanged(existing_facepack)
            shutil.copystat(
                existing_facepack.output_directory,
                staging,
                follow_symlinks=False,
            )
            keep_output_names = {
                entry.output_name
                for entry in existing_facepack.valid_entries
            }
            keep_output_names.update(
                "r-{}.png".format(unique_id)
                for unique_id in passthrough_unique_ids
            )
            keep_output_names.update(existing_facepack.passthrough_file_names)
            for snapshot in existing_facepack.file_snapshots:
                if snapshot.name in {_CONFIG_NAME, _MANIFEST_NAME}:
                    continue
                if not snapshot.name.startswith(".") and snapshot.name not in (
                    keep_output_names
                ):
                    continue
                try:
                    os.link(
                        existing_facepack.output_directory / snapshot.name,
                        staging / snapshot.name,
                        follow_symlinks=False,
                    )
                except OSError as exc:
                    raise FacepackError(
                        "기존 페이스팩 이미지를 복사하지 않고 보존할 수 없습니다: {}".format(
                            snapshot.name
                        )
                    ) from exc
        elif output_directory_preexisted:
            shutil.copystat(output_directory, staging, follow_symlinks=False)

        total_to_copy = len(copy_assignments)
        if total_to_copy == 0:
            report(90, "기존 얼굴 이미지는 그대로 유지합니다.")
        for index, assignment in enumerate(copy_assignments, 1):
            destination = staging / "r-{}.png".format(assignment.unique_id)
            copied_size += _copy_face_assignment(
                assignment,
                destination,
                source_root,
            )
            if index == total_to_copy or index % 100 == 0:
                report(
                    35 + int(index * 55 / total_to_copy),
                    "신규 얼굴 이미지 복사 중… {:,}/{:,}".format(
                        index, total_to_copy
                    ),
                )

        final_metadata: Dict[str, Dict[str, object]] = {}
        for entry in existing_by_uid.values():
            final_metadata[entry.unique_id] = {
                "unique_id": entry.unique_id,
                "output": entry.output_name,
                "source": entry.source_relative_path,
                "sha256": entry.digest,
                "category": entry.category,
                "gender_code": entry.gender_code,
                "preserved": True,
            }
        for assignment in plan.assignments:
            if assignment.unique_id in existing_by_uid:
                continue
            final_metadata[assignment.unique_id] = {
                "unique_id": assignment.unique_id,
                "output": "r-{}.png".format(assignment.unique_id),
                "source": assignment.source_relative_path,
                "sha256": assignment.digest,
                "category": assignment.category,
                "gender_code": assignment.gender_code,
                "preserved": assignment.preserved,
            }

        ordered_ids = sorted(final_metadata, key=int)
        manifest_assignments: List[Dict[str, object]] = []
        output_size = 0
        for unique_id in ordered_ids:
            entry = dict(final_metadata[unique_id])
            image_path = staging / str(entry["output"])
            image_snapshot = _regular_file_snapshot(image_path)
            entry["output_size"] = image_snapshot.size
            entry["output_mtime_ns"] = image_snapshot.mtime_ns
            manifest_assignments.append(entry)
            output_size += image_snapshot.size

        for unique_id in passthrough_unique_ids:
            output_size += _regular_file_snapshot(
                staging / "r-{}.png".format(unique_id)
            ).size

        config_path = staging / _CONFIG_NAME
        config_ids = sorted(
            set(ordered_ids) | set(passthrough_unique_ids),
            key=int,
        )
        config_path.write_text(_config_xml(config_ids), encoding="utf-8")
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        effective_project_id = project_id
        if effective_project_id is None and existing_facepack is not None:
            effective_project_id = existing_facepack.project_id
        manifest = {
            "format_version": FACEPACK_FORMAT_VERSION,
            "created_at": (
                existing_facepack.created_at
                if existing_facepack is not None and existing_facepack.created_at
                else now
            ),
            "updated_at": now,
            # Keep the manifest portable and avoid recording a user's absolute path.
            "source_root": Path(source_root).name,
            "target_count": plan.target_count,
            "image_count": len(config_ids),
            "managed_image_count": len(manifest_assignments),
            "passthrough_image_count": len(passthrough_unique_ids),
            "preserved_count": plan.preserved_count,
            "newly_assigned_count": plan.newly_assigned_count,
            "unassigned_count": plan.unassigned_count,
            "incremental": existing_facepack is not None,
            "copied_image_count": len(copy_assignments),
            "retained_image_count": len(config_ids) - len(copy_assignments),
            "assignments": manifest_assignments,
        }
        if effective_project_id is not None:
            manifest["project_id"] = effective_project_id
        manifest_path = staging / _MANIFEST_NAME
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if len(list(staging.glob("r-*.png"))) != len(config_ids):
            raise FacepackError("페이스팩 이미지 개수 검증에 실패했습니다.")

        try:
            if output_directory_preexisted:
                if existing_facepack is not None:
                    _require_existing_facepack_unchanged(existing_facepack)
                else:
                    if output_directory.is_symlink() or not output_directory.is_dir():
                        raise FacepackError(
                            "처리 중 선택한 출력 폴더가 변경되어 저장을 중단했습니다."
                        )
                    current_stat = output_directory.stat()
                    current_snapshot = (
                        current_stat.st_dev,
                        current_stat.st_ino,
                        current_stat.st_mtime_ns,
                    )
                    if (
                        current_snapshot != empty_output_snapshot
                        or next(output_directory.iterdir(), None) is not None
                    ):
                        raise FacepackError(
                            "처리 중 선택한 출력 폴더가 변경되어 저장을 중단했습니다."
                        )
                backup = _reserve_absent_directory_path(
                    output_directory.parent,
                    ".{}-backup-".format(output_directory.name),
                )
                os.replace(output_directory, backup)
            elif output_directory.exists() or output_directory.is_symlink():
                raise FileExistsError(
                    "처리 중 페이스팩 출력 폴더가 새로 생겨 저장을 중단했습니다: {}".format(
                        output_directory
                    )
                )
            try:
                os.replace(staging, output_directory)
            except Exception:
                if backup is not None and not output_directory.exists():
                    os.replace(backup, output_directory)
                    backup = None
                raise

            try:
                if post_publish is not None:
                    post_publish()
            except Exception:
                try:
                    os.replace(output_directory, staging)
                    if backup is not None:
                        os.replace(backup, output_directory)
                        backup = None
                except Exception as rollback_error:
                    if not output_directory.exists() and staging.exists():
                        try:
                            os.replace(staging, output_directory)
                        except OSError:
                            pass
                    raise FacepackError(
                        "데이터베이스 저장 실패 후 기존 페이스팩을 복원하지 못했습니다."
                    ) from rollback_error
                raise
        except Exception:
            raise
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        if backup is not None and not output_directory.exists():
            try:
                os.replace(backup, output_directory)
                backup = None
            except OSError:
                pass
        raise
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)
    return FacepackBuildResult(
        output_directory=output_directory,
        config_path=output_directory / _CONFIG_NAME,
        manifest_path=output_directory / _MANIFEST_NAME,
        image_count=len(config_ids),
        output_size=output_size,
        output_directory_preexisted=output_directory_preexisted,
        incremental=existing_facepack is not None,
        copied_image_count=len(copy_assignments),
        retained_image_count=len(config_ids) - len(copy_assignments),
        copied_size=copied_size,
    )

from __future__ import annotations

import hashlib
import os
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from .exporters import export_versioned_players, publish_latest_player_exports
from .facepack import (
    FaceAssignmentPlan,
    FacepackError,
    assign_faces,
    build_facepack as build_facepack_output,
    load_face_catalog,
    load_existing_facepack,
)
from .fm_save import (
    FMSaveArchive,
    InvalidFMSaveError,
    changed_person_name_unique_ids,
    extract_players_from_fm_save,
    find_installed_fm_database,
    index_basic_people_unique_ids,
    read_installed_nation_names,
    read_tad_zstd_database,
    parse_person_changes,
)
from .fmf_writer import repack_fmf_archive
from .koreanize import KoreanNameKoreanizer
from .name_csv import (
    NameCSVPaths,
    NameTranslationCSVError,
    export_name_csv_files,
    is_complete_korean_name,
    load_name_translation_csv,
    needs_manual_name_translation,
    validate_manual_translations,
)
from .save_localization import (
    GeneratedNameCandidate,
    PersonNameTranslation,
    analyze_active_name_candidates,
    analyze_generated_name_candidates,
    contains_hangul,
    rewrite_person_names_with_unused_slots,
)
from .storage import Database, now_iso
from .uint32_scanner import UInt32IndexScanner


ProgressCallback = Callable[[int, str], None]
FM_SAVE_PARSER_VERSION = 12
# v8-v11 use the same verified person UID mapping. v11 invalidates the old
# snapshot marker because the removed legacy list-import path could mutate player
# rows without invalidating that marker. Only local Korean names and face
# assignments are carried forward after the mandatory clean re-import.
FM_SAVE_COMPATIBLE_PREVIOUS_VERSIONS = {8, 9, 10, 11}
@dataclass
class ImportSummary:
    skipped: bool
    file_name: str
    total_count: int
    new_count: int
    changed_count: int
    unchanged_count: int
    output_csv: str
    output_json: str
    expected_player_count: int = 0
    decoded_player_count: int = 0
    decoded_actual_player_count: int = 0
    decoded_player_and_non_player_count: int = 0
    decoded_virtual_player_count: int = 0
    unresolved_player_count: int = 0
    field_coverage: Dict[str, int] = field(default_factory=dict)


@dataclass
class KoreanizedSaveSummary:
    output_path: str
    target_count: int
    unresolved_name_count: int
    unsupported_count: int
    translated_count: int
    already_korean_count: int
    preserved_custom_name_count: int
    unchanged_count: int
    rewritten_name_object_count: int
    redirected_reference_count: int
    cleared_full_name_count: int
    database_updated: bool
    translation_source: str = "automatic"


@dataclass
class NameCSVExportSummary:
    all_names_path: str
    english_translation_path: str
    total_player_count: int
    english_translation_count: int
    preserved_custom_name_count: int


@dataclass
class FacepackSummary:
    output_directory: str
    config_path: str
    manifest_path: str
    target_count: int
    image_count: int
    preserved_count: int
    newly_assigned_count: int
    duplicate_existing_reassigned_count: int
    invalid_existing_reassigned_count: int
    unassigned_count: int
    catalog_image_count: int
    duplicate_source_count: int
    cache_hits: int
    hashed_count: int
    output_size: int
    incremental: bool
    copied_image_count: int
    retained_image_count: int
    copied_size: int


class FMSaveImportError(Exception):
    """FM26 세이브를 가져오기 전에 발견한 입력 상태 오류."""


class SaveLocalizationError(Exception):
    """안전하게 한글화 세이브를 만들 수 없을 때 발생한다."""


def _component_name_translation(
    candidate: GeneratedNameCandidate,
    first_name: str,
    surname: str,
    common_name: Optional[str] = None,
) -> Tuple[PersonNameTranslation, str, bool]:
    """Build a full component-name rewrite and report whether no write is needed."""
    default_common_name = " ".join((first_name, surname))
    display_name = unicodedata.normalize(
        "NFC",
        " ".join((common_name if common_name is not None else default_common_name).split()),
    )
    original_first_name = unicodedata.normalize(
        "NFC",
        " ".join(candidate.first_name.split()),
    )
    original_surname = unicodedata.normalize(
        "NFC",
        " ".join(candidate.surname.split()),
    )
    original_common_name = unicodedata.normalize(
        "NFC",
        " ".join(candidate.full_or_common_name.split()),
    )
    translation = PersonNameTranslation(
        first_name=first_name,
        surname=surname,
        full_or_common_name=display_name,
    )
    already_complete = (
        first_name == original_first_name
        and surname == original_surname
        and original_common_name == display_name
        and contains_hangul(first_name)
        and contains_hangul(surname)
        and contains_hangul(display_name)
    )
    return translation, display_name, already_complete


def _uncreated_temporary_path(parent: Path, prefix: str, suffix: str) -> Path:
    """같은 파일시스템에서 충돌 없는 경로를 예약한 뒤 빈 파일은 제거한다."""
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=prefix,
        suffix=suffix,
        dir=str(parent),
    )
    descriptor_open = True
    temporary_path = Path(temporary_name)
    try:
        os.close(descriptor)
        descriptor_open = False
        temporary_path.unlink()
    finally:
        if descriptor_open:
            try:
                os.close(descriptor)
            except OSError:
                pass
            temporary_path.unlink(missing_ok=True)
    return temporary_path


class PlayerImportService:
    def __init__(self, database: Database, export_root: Path) -> None:
        self.database = database
        self.export_root = Path(export_root)

    @staticmethod
    def _hash_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def export_name_translation_csvs(
        self,
        project_id: int,
        source_path: Path,
        progress: Optional[ProgressCallback] = None,
    ) -> NameCSVExportSummary:
        """Export every named non-Korean player and the safely writable subset."""
        report = progress or (lambda percent, message: None)
        project = self.database.get_project(project_id)
        source = Path(source_path).expanduser().resolve(strict=True)
        if source.suffix.lower() != ".fm":
            raise SaveLocalizationError("FM26 .fm 세이브에서만 이름 CSV를 만들 수 있습니다.")

        latest = self.database.latest_successful_fm_import(project_id)
        if latest is None:
            raise SaveLocalizationError("먼저 이 프로젝트에서 FM26 세이브를 가져와 주세요.")
        report(4, "가져온 세이브와 현재 원본을 대조하는 중…")
        source_stat = source.stat()
        source_hash = self._hash_file(source)
        hashed_stat = source.stat()
        if (
            hashed_stat.st_size != source_stat.st_size
            or hashed_stat.st_mtime_ns != source_stat.st_mtime_ns
        ):
            raise SaveLocalizationError(
                "FM이 세이브를 저장하는 중 파일이 변경되었습니다. 저장이 끝난 뒤 다시 시도해 주세요."
            )
        expected_import_hash = "fm26-save-parser-v{}:{}".format(
            FM_SAVE_PARSER_VERSION, source_hash
        )
        if latest.get("file_hash") != expected_import_hash or not self.database.is_current_fm_snapshot(
            project_id, FM_SAVE_PARSER_VERSION, expected_import_hash
        ):
            raise SaveLocalizationError(
                "현재 원본은 마지막으로 가져온 세이브와 다릅니다. 먼저 다시 가져와 주세요."
            )

        report(18, "한글화되지 않은 전체 선수 이름을 읽는 중…")
        players = [
            player
            for player in self.database.list_players(project_id)
            if str(player.get("original_name") or "").strip()
            and not is_complete_korean_name(
                str(player.get("original_name") or "")
            )
        ]
        if not players:
            raise SaveLocalizationError("한글화되지 않은 이름 있는 선수를 찾지 못했습니다.")
        archive = FMSaveArchive(source)
        counts = {pool.type_name: pool.object_count for pool in archive.memory_pools()}
        expected_person_names = counts.get("PERSON_NAME", 0)
        if expected_person_names <= 0:
            raise InvalidFMSaveError("세이브에서 PERSON_NAME 메모리 풀을 찾지 못했습니다.")
        game_data = archive.read_entry("game_db.dat", max_output_size=512 * 1024 * 1024)
        person_changes_data = archive.read_entry(
            "person_db_changes.cmt", max_output_size=512 * 1024 * 1024
        )

        report(42, "번역 CSV에 넣을 선수 이름 구성요소를 확인하는 중…")
        installed_database = find_installed_fm_database(archive.game_version())
        if installed_database is None:
            raise SaveLocalizationError(
                "이 세이브 버전과 일치하는 macOS FM26 공식 DB를 찾지 못했습니다."
            )
        nation_names = read_installed_nation_names(installed_database)
        basic_people_data = read_tad_zstd_database(
            installed_database.basic_people_database,
            max_output_size=256 * 1024 * 1024,
        )
        official_unique_ids = index_basic_people_unique_ids(basic_people_data)
        analysis = analyze_active_name_candidates(
            game_data,
            expected_person_names,
            official_unique_ids,
            nation_names,
        )
        changed_name_unique_ids = changed_person_name_unique_ids(
            parse_person_changes(person_changes_data)
        )
        custom_name_unique_ids = frozenset(
            candidate.unique_id
            for candidate in analysis.candidates
            if candidate.is_generated
            and candidate.unique_id in changed_name_unique_ids
        )
        current_stat = source.stat()
        if (
            current_stat.st_size != source_stat.st_size
            or current_stat.st_mtime_ns != source_stat.st_mtime_ns
            or self._hash_file(source) != source_hash
        ):
            raise SaveLocalizationError(
                "처리 중 원본 세이브가 변경되어 CSV 생성을 중단했습니다."
            )
        report(76, "미한글 선수 목록과 이름·성·호칭 번역 CSV를 저장하는 중…")
        paths: NameCSVPaths = export_name_csv_files(
            self.export_root,
            project.name,
            players,
            analysis.candidates,
            source_save_sha256=source_hash,
            parser_version=FM_SAVE_PARSER_VERSION,
            custom_name_unique_ids=custom_name_unique_ids,
        )
        current_stat = source.stat()
        if (
            current_stat.st_size != source_stat.st_size
            or current_stat.st_mtime_ns != source_stat.st_mtime_ns
            or self._hash_file(source) != source_hash
            or not self.database.is_current_fm_snapshot(
                project_id, FM_SAVE_PARSER_VERSION, expected_import_hash
            )
        ):
            Path(paths.all_names_path).unlink(missing_ok=True)
            Path(paths.english_translation_path).unlink(missing_ok=True)
            raise SaveLocalizationError(
                "CSV 생성 중 원본 세이브 또는 프로젝트 선수 목록이 변경되었습니다."
            )
        untranslated_unique_ids = {
            int(str(player.get("unique_id") or "")) for player in players
        }
        translation_count = sum(
            1
            for candidate in analysis.candidates
            if candidate.unique_id in untranslated_unique_ids
            if candidate.unique_id not in custom_name_unique_ids
            and needs_manual_name_translation(candidate)
        )
        report(100, "미한글 선수 이름 CSV 두 개를 만들었습니다.")
        return NameCSVExportSummary(
            all_names_path=str(paths.all_names_path),
            english_translation_path=str(paths.english_translation_path),
            total_player_count=len(players),
            english_translation_count=translation_count,
            preserved_custom_name_count=sum(
                candidate.unique_id in custom_name_unique_ids
                for candidate in analysis.candidates
            ),
        )

    def create_facepack(
        self,
        project_id: int,
        faces_root: Path,
        output_directory: Path,
        progress: Optional[ProgressCallback] = None,
    ) -> FacepackSummary:
        """Assign external faces to the current direct-save player snapshot.

        The direct-save snapshot and complete generated-player gender data are
        mandatory so an older parser result cannot silently treat unknown-gender
        players as men. A valid app-created facepack is updated incrementally;
        every existing portrait is locked and only newly found generated players
        receive files. The old directory remains available for rollback until the
        SQLite update has committed.
        """
        report = progress or (lambda percent, message: None)
        self.database.get_project(project_id)
        latest = self.database.latest_successful_fm_import(project_id)
        if latest is None:
            raise FacepackError(
                "먼저 현재 버전에서 FM26 세이브(.fm)를 가져와 주세요."
            )
        import_hash = str(latest.get("file_hash") or "")

        def require_current_snapshot() -> None:
            if not import_hash or not self.database.is_current_fm_snapshot(
                project_id,
                FM_SAVE_PARSER_VERSION,
                import_hash,
            ):
                raise FacepackError(
                    "현재 프로젝트가 parser v{} FM26 직접 세이브 스냅샷이 아닙니다. "
                    "원본 .fm을 다시 가져와 주세요.".format(FM_SAVE_PARSER_VERSION)
                )

        require_current_snapshot()
        report(1, "생성선수와 성별 데이터 확인 중…")
        players = self.database.list_players(project_id)
        all_generated_players = [
            player for player in players if player.get("is_generated") == 1
        ]
        generated_players = [
            player
            for player in all_generated_players
            if str(player.get("original_name") or "").strip()
        ]
        blank_name_count = len(all_generated_players) - len(generated_players)
        if blank_name_count:
            report(
                2,
                "이름이 확인되지 않은 생성선수 {:,}명은 얼굴 배정에서 제외했습니다.".format(
                    blank_name_count
                ),
            )
        if not generated_players:
            raise FacepackError("얼굴을 배정할 이름 있는 생성선수가 없습니다.")
        missing_gender_count = sum(
            1
            for player in generated_players
            if player.get("gender_code") not in {0, 1}
        )
        if missing_gender_count:
            raise FacepackError(
                "생성선수 {:,}명의 성별을 확인할 수 없습니다. parser v{}로 원본 "
                ".fm을 다시 가져온 뒤 시도해 주세요.".format(
                    missing_gender_count,
                    FM_SAVE_PARSER_VERSION,
                )
            )

        existing_facepack = load_existing_facepack(
            output_directory,
            expected_project_id=project_id,
        )
        if existing_facepack is not None and existing_facepack.project_id is None:
            current_generated_ids = {
                str(player.get("unique_id") or "").strip()
                for player in generated_players
            }
            existing_ids = {
                entry.unique_id for entry in existing_facepack.valid_entries
            } | set(existing_facepack.passthrough_unique_ids)
            if not current_generated_ids.intersection(existing_ids):
                raise FacepackError(
                    "이전 버전 페이스팩이 현재 작업 프로젝트에서 만든 폴더인지 확인할 "
                    "수 없습니다. 같은 프로젝트의 기존 페이스팩이나 새 빈 폴더를 "
                    "선택해 주세요."
                )
        catalog = load_face_catalog(
            faces_root,
            self.database.path.parent / "face_asset_cache.sqlite3",
            report,
        )
        # Hashing a large external library can take long enough for another caller
        # to replace the project snapshot.  Refuse to build from stale player rows.
        require_current_snapshot()
        report(32, "기존 얼굴을 잠그고 얼굴 없는 생성선수를 배정하는 중…")
        assignment_players = generated_players
        locked_current_count = 0
        if existing_facepack is not None:
            # Every visible UID in the selected pack is immutable. Exclude it
            # from the allocator entirely, regardless of catalog availability,
            # gender metadata, duplicate content, or stale SQLite state.
            locked_ids = {
                entry.unique_id for entry in existing_facepack.valid_entries
            } | set(existing_facepack.passthrough_unique_ids)
            locked_current_count = sum(
                str(player.get("unique_id") or "").strip() in locked_ids
                for player in generated_players
            )
            assignment_players = [
                player
                for player in generated_players
                if str(player.get("unique_id") or "").strip() not in locked_ids
            ]
        new_plan = assign_faces(
            assignment_players,
            catalog,
            reserved_assignments=(
                existing_facepack.reserved_assignments
                if existing_facepack is not None
                else None
            ),
        )
        if not new_plan.assignments and existing_facepack is None:
            raise FacepackError(
                "선수 성별과 일치하는 얼굴 이미지가 없어 페이스팩을 만들 수 없습니다."
            )
        plan = FaceAssignmentPlan(
            assignments=new_plan.assignments,
            target_count=len(generated_players),
            preserved_count=locked_current_count + new_plan.preserved_count,
            newly_assigned_count=new_plan.newly_assigned_count,
            duplicate_existing_reassigned_count=0,
            invalid_existing_reassigned_count=0,
            unassigned_count=(
                len(generated_players)
                - locked_current_count
                - len(new_plan.assignments)
            ),
        )

        current_face_images = {
            str(player.get("unique_id") or "").strip(): str(
                player.get("face_image") or ""
            ).strip()
            for player in generated_players
        }
        face_images = {
            assignment.unique_id: assignment.source_relative_path
            for assignment in plan.assignments
            if current_face_images.get(assignment.unique_id, "")
            != assignment.source_relative_path
        }
        if existing_facepack is not None:
            for entry in existing_facepack.valid_entries:
                if (
                    entry.unique_id in current_face_images
                    and current_face_images[entry.unique_id]
                    != entry.source_relative_path
                ):
                    face_images[entry.unique_id] = entry.source_relative_path
        database_updated_count = 0

        def save_face_assignments() -> None:
            nonlocal database_updated_count
            require_current_snapshot()
            report(94, "얼굴 배정을 SQLite에 저장하는 중…")
            database_updated_count = self.database.update_face_images(
                project_id,
                face_images,
                expected_parser_version=FM_SAVE_PARSER_VERSION,
                expected_import_hash=import_hash,
            )
            if database_updated_count != len(face_images):
                raise FacepackError(
                    "페이스팩 생성 중 선수 목록이 변경되어 얼굴 배정을 저장하지 못했습니다."
                )

        build_result = build_facepack_output(
            plan,
            output_directory,
            catalog.root,
            report,
            project_id=project_id,
            existing_facepack=existing_facepack,
            post_publish=save_face_assignments,
        )

        report(100, "생성선수 페이스팩 만들기가 완료되었습니다.")
        return FacepackSummary(
            output_directory=str(build_result.output_directory),
            config_path=str(build_result.config_path),
            manifest_path=str(build_result.manifest_path),
            target_count=plan.target_count,
            image_count=build_result.image_count,
            preserved_count=plan.preserved_count,
            newly_assigned_count=plan.newly_assigned_count,
            duplicate_existing_reassigned_count=(
                plan.duplicate_existing_reassigned_count
            ),
            invalid_existing_reassigned_count=(
                plan.invalid_existing_reassigned_count
            ),
            unassigned_count=plan.unassigned_count,
            catalog_image_count=len(catalog.assets),
            duplicate_source_count=catalog.duplicate_content_count,
            cache_hits=catalog.cache_hits,
            hashed_count=catalog.hashed_count,
            output_size=build_result.output_size,
            incremental=build_result.incremental,
            copied_image_count=build_result.copied_image_count,
            retained_image_count=build_result.retained_image_count,
            copied_size=build_result.copied_size,
        )

    def create_koreanized_save(
        self,
        project_id: int,
        source_path: Path,
        output_path: Path,
        progress: Optional[ProgressCallback] = None,
        *,
        overwrite: bool = False,
        koreanizer: Optional[KoreanNameKoreanizer] = None,
        translation_csv_path: Optional[Path] = None,
    ) -> KoreanizedSaveSummary:
        """가져온 FM26 세이브의 검증된 선수 이름을 바꾼 새 `.fm`을 만든다.

        원본은 열어서 읽기만 한다. 새 세이브는 같은 폴더의 임시 파일로 먼저
        재패키징하고 다시 파싱해 검증한 다음에만 목표 경로로 원자적으로 옮긴다.
        수동 CSV 경로는 공식·생성선수 모두를 포함하고, 내부 자동
        한글화 경로는 기존 호환을 위해 생성선수로 제한한다.
        """
        report = progress or (lambda percent, message: None)
        source = Path(source_path).expanduser().resolve(strict=True)
        destination = Path(
            os.path.abspath(os.fspath(Path(output_path).expanduser()))
        )
        if source.suffix.lower() != ".fm" or destination.suffix.lower() != ".fm":
            raise SaveLocalizationError("입력과 출력 파일은 모두 .fm 확장자여야 합니다.")
        try:
            same_file = os.path.samefile(source, destination)
        except (FileNotFoundError, OSError):
            same_file = source == destination.resolve(strict=False)
        if same_file:
            raise SaveLocalizationError("원본 FM 세이브는 덮어쓸 수 없습니다.")
        destination_snapshot: Optional[Tuple[int, int, int, int, str]] = None
        destination_present = destination.exists() or destination.is_symlink()
        if destination_present:
            if not overwrite:
                raise FileExistsError(
                    "출력 세이브가 이미 존재합니다: {}".format(destination)
                )
            if destination.is_symlink() or not destination.is_file():
                raise SaveLocalizationError(
                    "기존 출력은 일반 .fm 파일일 때만 교체할 수 있습니다."
                )
            destination_stat = destination.stat()
            destination_snapshot = (
                destination_stat.st_dev,
                destination_stat.st_ino,
                destination_stat.st_size,
                destination_stat.st_mtime_ns,
                self._hash_file(destination),
            )

        latest = self.database.latest_successful_fm_import(project_id)
        if latest is None:
            raise SaveLocalizationError(
                "먼저 이 프로젝트에서 FM26 세이브(.fm)를 가져와 주세요."
            )

        report(3, "가져온 세이브와 현재 원본을 대조하는 중…")
        source_stat = source.stat()
        source_hash = self._hash_file(source)
        expected_import_hash = "fm26-save-parser-v{}:{}".format(
            FM_SAVE_PARSER_VERSION, source_hash
        )
        if latest.get("file_hash") != expected_import_hash or not (
            self.database.is_current_fm_snapshot(
                project_id,
                FM_SAVE_PARSER_VERSION,
                expected_import_hash,
            )
        ):
            raise SaveLocalizationError(
                "현재 원본은 마지막으로 가져온 세이브와 다릅니다. 먼저 다시 가져와 주세요."
            )

        manual_translation_file = None
        if translation_csv_path is not None:
            report(5, "번역 CSV 형식과 원본 세이브 정보를 확인하는 중…")
            try:
                manual_translation_file = load_name_translation_csv(
                    Path(translation_csv_path)
                )
            except NameTranslationCSVError as exc:
                raise SaveLocalizationError(str(exc)) from exc
            if manual_translation_file.source_save_sha256 != source_hash:
                raise SaveLocalizationError(
                    "이 번역 CSV는 현재 선택한 원본 세이브에서 내보낸 파일이 아닙니다."
                )
            if manual_translation_file.parser_version != FM_SAVE_PARSER_VERSION:
                raise SaveLocalizationError(
                    "앱 파서 버전이 달라졌습니다. 원본 세이브에서 번역 CSV를 다시 내보내 주세요."
                )

        report(9, "FM26 세이브 구조와 이름 풀을 읽는 중…")
        archive = FMSaveArchive(source)
        original_entry_paths = tuple(entry.path for entry in archive.entries)
        counts = {pool.type_name: pool.object_count for pool in archive.memory_pools()}
        expected_person_names = counts.get("PERSON_NAME", 0)
        if expected_person_names <= 0:
            raise InvalidFMSaveError("세이브에서 PERSON_NAME 메모리 풀을 찾지 못했습니다.")
        game_entry_path = archive.get_entry("game_db.dat").path
        external_entries = tuple(
            entry for entry in archive.entries if entry.path != game_entry_path
        )
        report(11, "다른 FMF 항목의 이름 색인 충돌을 검사하는 중…")
        external_index_scanner = UInt32IndexScanner(expected_person_names)
        for entry_number, entry in enumerate(external_entries, start=1):
            external_index_scanner.scan_entry(archive.iter_entry(entry.path))
            if entry_number == len(external_entries) or entry_number % 128 == 0:
                report(
                    11 + int(entry_number * 5 / max(1, len(external_entries))),
                    "다른 FMF 항목 안전 검사 중… {:,}/{:,}".format(
                        entry_number,
                        len(external_entries),
                    ),
                )
        external_reserved_bitmap = bytes(external_index_scanner.bitmap)
        del external_index_scanner, external_entries

        report(17, "FM26 이름 풀과 선수 데이터를 읽는 중…")
        game_data = archive.read_entry(
            "game_db.dat", max_output_size=512 * 1024 * 1024
        )
        person_changes_data = archive.read_entry(
            "person_db_changes.cmt", max_output_size=512 * 1024 * 1024
        )

        report(18, "FM26 공식 인물과 국가 정보를 대조하는 중…")
        installed_database = find_installed_fm_database(archive.game_version())
        if installed_database is None:
            raise SaveLocalizationError(
                "이 세이브 버전과 일치하는 macOS FM26 공식 DB를 찾지 못했습니다."
            )
        nation_names = read_installed_nation_names(installed_database)
        basic_people_data = read_tad_zstd_database(
            installed_database.basic_people_database,
            max_output_size=256 * 1024 * 1024,
        )
        official_unique_ids = index_basic_people_unique_ids(basic_people_data)
        del basic_people_data

        if manual_translation_file is not None:
            report(29, "번역 CSV를 적용할 전체 선수의 이름 참조를 선별하는 중…")
            candidate_analysis = analyze_active_name_candidates(
                game_data,
                expected_person_names,
                official_unique_ids,
                nation_names,
            )
            total_scope_count = candidate_analysis.total_active_count
            target_scope_label = "선수"
        else:
            report(29, "한글화할 생성선수의 이름 참조를 선별하는 중…")
            candidate_analysis = analyze_generated_name_candidates(
                game_data,
                expected_person_names,
                official_unique_ids,
                nation_names,
            )
            total_scope_count = candidate_analysis.total_active_generated_count
            target_scope_label = "생성선수"
        del official_unique_ids, nation_names, installed_database
        all_candidates = candidate_analysis.candidates
        if not all_candidates:
            raise SaveLocalizationError(
                "안전하게 이름을 바꿀 수 있는 {}를 찾지 못했습니다.".format(
                    target_scope_label
                )
            )
        custom_name_unique_ids = changed_person_name_unique_ids(
            parse_person_changes(person_changes_data)
        )
        preserved_custom_name_ids = {
            candidate.unique_id
            for candidate in all_candidates
            if candidate.is_generated
            and candidate.unique_id in custom_name_unique_ids
        }
        candidates = tuple(
            candidate
            for candidate in all_candidates
            if candidate.unique_id not in preserved_custom_name_ids
        )
        if not candidates:
            raise SaveLocalizationError(
                "이름 구조가 확인된 {}에는 모두 별도 이름 변경이 있어 원문을 "
                "보존했습니다.".format(target_scope_label)
            )
        manual_rows_by_uid = {}
        if translation_csv_path is not None:
            report(30, "번역 CSV 형식과 원본 세이브 정보를 확인하는 중…")
            try:
                assert manual_translation_file is not None
                validated_manual_rows = validate_manual_translations(
                    manual_translation_file,
                    candidates,
                    source_save_sha256=source_hash,
                    parser_version=FM_SAVE_PARSER_VERSION,
                )
            except NameTranslationCSVError as exc:
                raise SaveLocalizationError(str(exc)) from exc
            manual_rows_by_uid = {
                row.unique_id: row for row in validated_manual_rows
            }
            candidates_to_translate = tuple(
                candidate
                for candidate in candidates
                if candidate.unique_id in manual_rows_by_uid
            )
        else:
            candidates_to_translate = candidates

        dictionary = {
            (
                unicodedata.normalize("NFC", original),
                unicodedata.normalize("NFC", nationality),
            ): row
            for (original, nationality), row in self.database.list_name_dictionary().items()
        }
        engine = None if manual_translation_file is not None else (
            koreanizer or KoreanNameKoreanizer()
        )
        translations: Dict[int, PersonNameTranslation] = {}
        display_names: Dict[int, str] = {}
        already_korean_ids: set[int] = set()
        unchanged_translation_ids: set[int] = set()
        pending_dictionary: Dict[
            Tuple[str, str], Tuple[str, str, str, str, float]
        ] = {}

        def is_complete_korean_component(value: str) -> bool:
            return contains_hangul(value) and not any(
                character.isascii() and character.isalpha()
                for character in value
            )

        def koreanize_component(value: str, nationality: str) -> str:
            normalized_value = unicodedata.normalize("NFC", (value or "").strip())
            normalized_nation = unicodedata.normalize("NFC", (nationality or "").strip())
            if not normalized_value:
                return ""
            cached = dictionary.get((normalized_value, normalized_nation))
            if cached is None:
                cached = dictionary.get((normalized_value, ""))
            if cached and is_complete_korean_component(
                str(cached.get("korean_name") or "")
            ):
                return str(cached["korean_name"])
            result = engine.koreanize(
                original_name=normalized_value,
                nationality=normalized_nation,
            )
            if is_complete_korean_component(
                result.korean_name
            ) and result.source != "already_korean":
                pending_dictionary[(normalized_value, normalized_nation)] = (
                    normalized_value,
                    normalized_nation,
                    result.korean_name,
                    result.source,
                    result.confidence,
                )
            return result.korean_name

        total_candidates = len(candidates_to_translate)
        for index, candidate in enumerate(candidates_to_translate, start=1):
            if manual_translation_file is not None:
                manual_row = manual_rows_by_uid[candidate.unique_id]
                first_name = manual_row.korean_first_name
                surname = manual_row.korean_surname
                common_name = manual_row.korean_common_name
                pending_dictionary[
                    (candidate.first_name, candidate.nationality)
                ] = (
                    candidate.first_name,
                    candidate.nationality,
                    first_name,
                    "manual_csv",
                    1.0,
                )
                pending_dictionary[
                    (candidate.surname, candidate.nationality)
                ] = (
                    candidate.surname,
                    candidate.nationality,
                    surname,
                    "manual_csv",
                    1.0,
                )
            else:
                first_name = koreanize_component(
                    candidate.first_name, candidate.nationality
                )
                surname = koreanize_component(
                    candidate.surname, candidate.nationality
                )
                common_name = None
            if not (
                is_complete_korean_component(first_name)
                and is_complete_korean_component(surname)
            ):
                unchanged_translation_ids.add(candidate.unique_id)
                continue

            # FM's third name pool is its display/common-name (호칭) field. A
            # manual CSV supplies the exact country-appropriate order; automatic
            # callers retain the first-name + surname fallback.
            translation, display_name, already_complete = (
                _component_name_translation(
                    candidate,
                    first_name,
                    surname,
                    common_name,
                )
            )
            if already_complete:
                already_korean_ids.add(candidate.unique_id)
            elif is_complete_korean_component(display_name):
                translations[candidate.unique_id] = translation
                display_names[candidate.unique_id] = display_name
            else:
                unchanged_translation_ids.add(candidate.unique_id)
            if index == total_candidates or index % 500 == 0:
                report(
                    32 + int(index * 18 / total_candidates),
                    "{} 이름 반영 중… {:,}/{:,}명".format(
                        "번역 CSV" if manual_translation_file is not None else "선수",
                        index, total_candidates
                    ),
                )

        report(53, "미사용 이름 슬롯을 찾아 선수 참조를 안전하게 바꾸는 중…")
        del dictionary, engine, candidates_to_translate
        localization = rewrite_person_names_with_unused_slots(
            game_data,
            expected_person_names,
            translations,
            external_reserved_bitmap=external_reserved_bitmap,
        )
        del external_reserved_bitmap
        if not localization.rewritten_unique_ids:
            raise SaveLocalizationError("새로 한글화할 선수 이름이 없습니다.")
        del game_data

        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = _uncreated_temporary_path(
            destination.parent,
            prefix=".{}-검증중-".format(destination.stem),
            suffix=".fm",
        )
        published = False
        try:
            report(62, "원본의 나머지 데이터를 보존해 새 FM 세이브를 패키징하는 중…")
            repack_result = repack_fmf_archive(
                source,
                temporary_path,
                {
                    "game_db.dat": localization.data,
                },
            )
            if repack_result.replaced_entries != ("game_db.dat",):
                raise SaveLocalizationError("예상하지 않은 FMF 내부 항목이 교체되었습니다.")

            report(86, "새 세이브를 다시 열어 한글 이름 객체와 참조를 검증하는 중…")
            rebuilt = FMSaveArchive(temporary_path)
            if tuple(entry.path for entry in rebuilt.entries) != original_entry_paths:
                raise SaveLocalizationError("재패키징 후 FMF 항목 구성이 달라졌습니다.")
            if (
                rebuilt.archive_title != archive.archive_title
                or rebuilt.header.metadata != archive.header.metadata
                or rebuilt.header.flags != archive.header.flags
            ):
                raise SaveLocalizationError("재패키징 후 FMF 메타데이터가 달라졌습니다.")
            rebuilt_counts = {
                pool.type_name: pool.object_count for pool in rebuilt.memory_pools()
            }
            if rebuilt_counts != counts:
                raise SaveLocalizationError("한글화 중 FM 메모리 풀 개수가 바뀌었습니다.")
            expected_game_data = memoryview(localization.data)
            rebuilt_offset = 0
            rebuilt_matches = True
            for rebuilt_chunk in rebuilt.iter_entry("game_db.dat"):
                rebuilt_end = rebuilt_offset + len(rebuilt_chunk)
                if (
                    rebuilt_end > len(expected_game_data)
                    or memoryview(rebuilt_chunk)
                    != expected_game_data[rebuilt_offset:rebuilt_end]
                ):
                    rebuilt_matches = False
                    break
                rebuilt_offset = rebuilt_end
            if rebuilt_offset != len(expected_game_data):
                rebuilt_matches = False
            expected_game_data.release()
            if not rebuilt_matches:
                raise SaveLocalizationError(
                    "재패키징한 선수 데이터가 한글화 결과와 다릅니다."
                )
            rebuilt_person_changes = rebuilt.read_entry(
                "person_db_changes.cmt", max_output_size=512 * 1024 * 1024
            )
            if rebuilt_person_changes != person_changes_data:
                raise SaveLocalizationError(
                    "한글화 대상이 아닌 인물 변경 데이터가 바뀌었습니다."
                )

            report(94, "원본이 처리 중 변경되지 않았는지 최종 확인하는 중…")
            current_stat = source.stat()
            if (
                current_stat.st_size != source_stat.st_size
                or current_stat.st_mtime_ns != source_stat.st_mtime_ns
                or self._hash_file(source) != source_hash
            ):
                raise SaveLocalizationError(
                    "처리 중 원본 세이브가 변경되어 새 파일 생성을 중단했습니다."
                )

            if destination_snapshot is not None:
                if destination.is_symlink() or not destination.is_file():
                    raise SaveLocalizationError(
                        "처리 중 기존 출력 파일이 바뀌어 교체를 중단했습니다."
                    )
                current_destination_stat = destination.stat()
                current_destination_snapshot = (
                    current_destination_stat.st_dev,
                    current_destination_stat.st_ino,
                    current_destination_stat.st_size,
                    current_destination_stat.st_mtime_ns,
                    self._hash_file(destination),
                )
                if current_destination_snapshot != destination_snapshot:
                    raise SaveLocalizationError(
                        "처리 중 기존 출력 세이브가 변경되어 교체를 중단했습니다."
                    )
                os.replace(temporary_path, destination)
            else:
                try:
                    os.link(temporary_path, destination)
                except FileExistsError as exc:
                    raise FileExistsError(
                        "출력 세이브가 이미 존재합니다: {}".format(destination)
                    ) from exc
                temporary_path.unlink()
            published = True
        finally:
            if not published:
                temporary_path.unlink(missing_ok=True)

        database_updated = True
        rewritten_unique_ids = set(localization.rewritten_unique_ids)
        cleared_full_name_unique_ids = set(
            localization.cleared_full_name_unique_ids
        )
        korean_names = {
            str(unique_id): (
                " ".join(
                    (
                        translations[unique_id].first_name,
                        translations[unique_id].surname,
                    )
                )
                if unique_id in cleared_full_name_unique_ids
                else display_name
            )
            for unique_id, display_name in display_names.items()
            if unique_id in rewritten_unique_ids
            and contains_hangul(display_name)
        }
        try:
            if not self.database.is_current_fm_snapshot(
                project_id,
                FM_SAVE_PARSER_VERSION,
                expected_import_hash,
            ):
                raise RuntimeError("한글화 처리 중 프로젝트 선수 목록이 변경되었습니다.")
            updated_count = self.database.update_korean_names(
                project_id,
                korean_names,
                expected_parser_version=FM_SAVE_PARSER_VERSION,
                expected_import_hash=expected_import_hash,
            )
            if updated_count != len(korean_names):
                raise RuntimeError("한글 이름 일부를 SQLite에 저장하지 못했습니다.")
            self.database.upsert_name_dictionary(pending_dictionary.values())
        except Exception:
            database_updated = False

        report(100, "한글화 FM26 세이브 생성과 검증이 완료되었습니다.")
        return KoreanizedSaveSummary(
            output_path=str(destination),
            target_count=(
                len(manual_rows_by_uid)
                if manual_translation_file is not None
                else len(candidates)
            ),
            unresolved_name_count=(
                total_scope_count - len(all_candidates)
            ),
            unsupported_count=len(localization.unsupported_unique_ids),
            translated_count=len(localization.rewritten_unique_ids),
            already_korean_count=len(already_korean_ids),
            preserved_custom_name_count=len(preserved_custom_name_ids),
            unchanged_count=len(unchanged_translation_ids),
            rewritten_name_object_count=localization.rewritten_name_object_count,
            redirected_reference_count=localization.redirected_reference_count,
            cleared_full_name_count=localization.cleared_full_name_count,
            database_updated=database_updated,
            translation_source=(
                "manual_csv" if manual_translation_file is not None else "automatic"
            ),
        )

    def import_fm_save(
        self, project_id: int, file_path: Path, progress: Optional[ProgressCallback] = None
    ) -> ImportSummary:
        """FM26 `.fm`에서 검증된 선수 레코드를 직접 가져온다."""
        progress = progress or (lambda percent, message: None)
        path = Path(file_path).expanduser().resolve()
        if path.suffix.lower() != ".fm":
            raise FMSaveImportError("FM26 .fm 세이브 파일만 가져올 수 있습니다.")
        if not path.is_file():
            raise FMSaveImportError("선택한 FM26 세이브를 찾을 수 없습니다.")

        project = self.database.get_project(project_id)
        progress(3, "FM26 세이브 파일 확인 중…")
        source_stat = path.stat()
        source_hash = self._hash_file(path)
        hashed_stat = path.stat()
        if (
            hashed_stat.st_size != source_stat.st_size
            or hashed_stat.st_mtime_ns != source_stat.st_mtime_ns
        ):
            raise FMSaveImportError(
                "FM이 세이브를 저장하는 중 파일이 변경되었습니다. "
                "저장이 끝난 뒤 다시 가져와 주세요."
            )
        file_hash = "fm26-save-parser-v{}:{}".format(
            FM_SAVE_PARSER_VERSION, source_hash
        )
        file_size = hashed_stat.st_size
        skipped = self.database.record_identical_fm_import_if_current(
            project_id=project_id,
            parser_version=FM_SAVE_PARSER_VERSION,
            file_path=str(path),
            file_name=path.name,
            file_hash=file_hash,
            file_size=file_size,
            imported_at=now_iso(),
        )
        if skipped is not None:
            progress(100, "이미 처리한 동일한 FM26 세이브입니다.")
            return ImportSummary(
                skipped=True,
                file_name=path.name,
                total_count=skipped.total_count,
                new_count=0,
                changed_count=0,
                unchanged_count=skipped.total_count,
                output_csv=skipped.output_csv,
                output_json=skipped.output_json,
            )

        expected_snapshot = self.database.capture_fm_snapshot_identity(project_id)
        try:
            extraction = extract_players_from_fm_save(path, progress)
            current_stat = path.stat()
            if (
                current_stat.st_size != source_stat.st_size
                or current_stat.st_mtime_ns != source_stat.st_mtime_ns
                or self._hash_file(path) != source_hash
            ):
                raise FMSaveImportError(
                    "가져오는 동안 FM 세이브가 변경되었습니다. FM의 저장이 끝난 뒤 "
                    "다시 가져오거나 세이브 복사본을 선택해 주세요."
                )
            imported_at = now_iso()

            def write_versioned_exports(all_players, applied):
                metadata = {
                    "source_file": path.name,
                    "source_format": "fm26-save",
                    "parser_version": FM_SAVE_PARSER_VERSION,
                    "source_sha256": source_hash,
                    "generated_player_count": extraction.generated_player_count,
                    "field_coverage": extraction.field_coverage,
                    "total_count": len(all_players),
                    "new_count": applied.new_count,
                    "changed_count": applied.changed_count,
                    "unchanged_count": applied.unchanged_count,
                }
                progress(96, "CSV와 JSON을 생성 중…")
                return export_versioned_players(
                    self.export_root, project.name, all_players, metadata
                )

            progress(90, "고유번호를 비교하고 SQLite에 저장 중…")
            committed = self.database.commit_fm_snapshot_import(
                project_id=project_id,
                players=extraction.players,
                import_hash=file_hash,
                parser_version=FM_SAVE_PARSER_VERSION,
                compatible_previous_versions=FM_SAVE_COMPATIBLE_PREVIOUS_VERSIONS,
                expected_snapshot=expected_snapshot,
                file_path=str(path),
                file_name=path.name,
                file_size=file_size,
                encoding="binary/fmf+zstd",
                imported_at=imported_at,
                export_callback=write_versioned_exports,
            )
            try:
                publish_latest_player_exports(
                    committed.output_csv, committed.output_json
                )
            except Exception:
                # Versioned files and their owning success row are authoritative.
                # A latest-alias problem must not turn a committed import into a
                # failure or delete its recoverable output pair.
                pass
            progress(100, "FM26 세이브 가져오기가 완료되었습니다.")
            return ImportSummary(
                skipped=False,
                file_name=path.name,
                total_count=len(committed.players),
                new_count=committed.applied.new_count,
                changed_count=committed.applied.changed_count,
                unchanged_count=committed.applied.unchanged_count,
                output_csv=str(committed.output_csv),
                output_json=str(committed.output_json),
                expected_player_count=extraction.expected_player_count,
                decoded_player_count=extraction.decoded_player_count,
                decoded_actual_player_count=extraction.decoded_actual_player_count,
                decoded_player_and_non_player_count=(
                    extraction.decoded_player_and_non_player_count
                ),
                decoded_virtual_player_count=extraction.decoded_virtual_player_count,
                unresolved_player_count=extraction.unresolved_player_count,
                field_coverage=extraction.field_coverage,
            )
        except Exception as exc:
            try:
                self.database.record_import(
                    project_id=project_id,
                    file_path=str(path),
                    file_name=path.name,
                    file_hash=file_hash,
                    file_size=file_size,
                    file_format="fm26-save",
                    encoding="binary/fmf+zstd",
                    status="failed",
                    error_message=str(exc),
                )
            except Exception:
                # Import-history recording is diagnostic. Preserve the actual
                # parse/export/commit error when even that diagnostic write fails.
                pass
            raise

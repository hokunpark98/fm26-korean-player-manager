from __future__ import annotations

import csv
import os
import tempfile
import unicodedata
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Sequence, TextIO, Tuple

from .paths import safe_project_folder
from .save_localization import GeneratedNameCandidate, contains_hangul


NAME_TRANSLATION_CSV_SCHEMA_VERSION = 2
MAX_TRANSLATION_CSV_BYTES = 64 * 1024 * 1024
MAX_TRANSLATION_ROWS = 100_000
MAX_TEXT_LENGTH = 512

ALL_NAME_FIELDS = (
    "unique_id",
    "original_name",
    "original_first_name",
    "original_surname",
    "original_common_name",
    "current_korean_name",
    "nationality",
    "is_generated",
    "name_language",
    "common_name_language",
    "manual_apply_supported",
    "manual_apply_reason",
)
TRANSLATION_FIELDS = (
    "schema_version",
    "parser_version",
    "source_save_sha256",
    "unique_id",
    "original_name",
    "original_first_name",
    "original_surname",
    "original_common_name",
    "nationality",
    "korean_first_name",
    "korean_surname",
    "korean_common_name",
)


class NameTranslationCSVError(ValueError):
    """A translation CSV is malformed or does not belong to the selected save."""


@dataclass(frozen=True)
class ManualNameTranslation:
    unique_id: int
    original_name: str
    original_first_name: str
    original_surname: str
    original_common_name: str
    nationality: str
    korean_first_name: str
    korean_surname: str
    korean_common_name: str


@dataclass(frozen=True)
class ManualNameTranslationFile:
    source_save_sha256: str
    parser_version: int
    row_count: int
    blank_translation_count: int
    translations: Mapping[int, ManualNameTranslation]


@dataclass(frozen=True)
class NameCSVPaths:
    all_names_path: Path
    english_translation_path: Path


def _clean(value: object) -> str:
    return unicodedata.normalize("NFC", " ".join(str(value or "").split()))


def _contains_ascii_letters(value: str) -> bool:
    return any(character.isascii() and character.isalpha() for character in value)


def is_complete_korean_name(value: str) -> bool:
    clean = _clean(value)
    return bool(clean) and contains_hangul(clean) and not _contains_ascii_letters(clean)


def name_language(value: object) -> str:
    clean = _clean(value)
    if not clean:
        return "없음"
    if is_complete_korean_name(clean):
        return "한글"
    if _contains_ascii_letters(clean):
        return "영문 포함"
    return "기타"


def needs_manual_name_translation(candidate: GeneratedNameCandidate) -> bool:
    """Select a candidate when any saved display component is not Korean."""
    return any(
        not is_complete_korean_name(value)
        for value in (
            candidate.first_name,
            candidate.surname,
            candidate.full_or_common_name,
        )
    )


@contextmanager
def _atomic_csv_writer(path: Path) -> Iterator[TextIO]:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".fm26-names-", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write("\ufeff")
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def export_name_csv_files(
    export_root: Path,
    project_name: str,
    players: Sequence[Mapping[str, object]],
    candidates: Sequence[GeneratedNameCandidate],
    *,
    source_save_sha256: str,
    parser_version: int,
    custom_name_unique_ids: Sequence[int] = (),
) -> NameCSVPaths:
    """Export named, non-Korean active players and the safely writable subset."""
    project_dir = Path(export_root) / safe_project_folder(project_name) / "exports"
    version = "{}-{}".format(
        datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f"),
        uuid.uuid4().hex[:12],
    )
    all_path = project_dir / "{}_untranslated_player_names.csv".format(version)
    translation_path = project_dir / "{}_untranslated_name_translation.csv".format(
        version
    )
    untranslated_players = tuple(
        player
        for player in players
        if _clean(player.get("original_name"))
        and not is_complete_korean_name(_clean(player.get("original_name")))
    )
    untranslated_ids = {
        int(str(player.get("unique_id") or ""))
        for player in untranslated_players
        if str(player.get("unique_id") or "").isdigit()
    }
    candidate_by_uid = {
        candidate.unique_id: candidate for candidate in candidates
    }
    custom_ids = set(custom_name_unique_ids)
    translation_candidates = tuple(
        candidate
        for candidate in candidates
        if candidate.unique_id in untranslated_ids
        if candidate.unique_id not in custom_ids
        and needs_manual_name_translation(candidate)
    )
    translation_ids = {candidate.unique_id for candidate in translation_candidates}

    try:
        with _atomic_csv_writer(all_path) as handle:
            writer = csv.DictWriter(handle, fieldnames=ALL_NAME_FIELDS)
            writer.writeheader()
            for player in untranslated_players:
                generated = (
                    player.get("is_generated") == 1
                    or player.get("is_generated") is True
                )
                try:
                    unique_id = int(str(player.get("unique_id") or ""))
                except ValueError:
                    unique_id = -1
                original_name = _clean(player.get("original_name"))
                candidate = candidate_by_uid.get(unique_id)
                if unique_id in translation_ids:
                    supported, reason = "yes", "translation CSV에 포함"
                elif unique_id in custom_ids:
                    supported, reason = "no", "사용자 지정 이름 보존"
                elif not original_name:
                    supported, reason = "no", "이름 문자열·참조 미해석"
                elif unique_id not in candidate_by_uid:
                    supported, reason = (
                        "no",
                        "이름 참조 미해석"
                        if generated
                        else "공식 DB 이름만 존재·세이브 이름 참조 없음",
                    )
                else:
                    supported, reason = "no", "안전한 번역 대상이 아님"
                writer.writerow(
                    {
                        "unique_id": player.get("unique_id") or "",
                        "original_name": original_name,
                        "original_first_name": _clean(
                            candidate.first_name if candidate is not None else ""
                        ),
                        "original_surname": _clean(
                            candidate.surname if candidate is not None else ""
                        ),
                        "original_common_name": _clean(
                            candidate.full_or_common_name
                            if candidate is not None
                            else ""
                        ),
                        "current_korean_name": _clean(player.get("korean_name")),
                        "nationality": _clean(player.get("nationality")),
                        "is_generated": "yes" if generated else "no",
                        "name_language": name_language(player.get("original_name")),
                        "common_name_language": name_language(
                            candidate.full_or_common_name
                            if candidate is not None
                            else ""
                        ),
                        "manual_apply_supported": supported,
                        "manual_apply_reason": reason,
                    }
                )

        with _atomic_csv_writer(translation_path) as handle:
            writer = csv.DictWriter(handle, fieldnames=TRANSLATION_FIELDS)
            writer.writeheader()
            for candidate in translation_candidates:
                writer.writerow(
                    {
                        "schema_version": NAME_TRANSLATION_CSV_SCHEMA_VERSION,
                        "parser_version": parser_version,
                        "source_save_sha256": source_save_sha256,
                        "unique_id": candidate.unique_id,
                        "original_name": _clean(candidate.original_name),
                        "original_first_name": _clean(candidate.first_name),
                        "original_surname": _clean(candidate.surname),
                        "original_common_name": _clean(
                            candidate.full_or_common_name
                        ),
                        "nationality": _clean(candidate.nationality),
                        "korean_first_name": "",
                        "korean_surname": "",
                        "korean_common_name": "",
                    }
                )
    except Exception:
        all_path.unlink(missing_ok=True)
        translation_path.unlink(missing_ok=True)
        raise
    return NameCSVPaths(all_path, translation_path)


def load_name_translation_csv(path: Path) -> ManualNameTranslationFile:
    source = Path(path).expanduser().resolve(strict=True)
    if source.suffix.lower() != ".csv":
        raise NameTranslationCSVError("번역 파일은 .csv 확장자여야 합니다.")
    if source.stat().st_size > MAX_TRANSLATION_CSV_BYTES:
        raise NameTranslationCSVError("번역 CSV가 허용 크기 64MB를 넘습니다.")

    translations: Dict[int, ManualNameTranslation] = {}
    seen_ids: set[int] = set()
    source_hashes: set[str] = set()
    parser_versions: set[int] = set()
    blank_count = 0
    row_count = 0
    try:
        with source.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            missing = [field for field in TRANSLATION_FIELDS if field not in (reader.fieldnames or ())]
            if missing:
                raise NameTranslationCSVError(
                    "번역 CSV 필수 열이 없습니다: {}".format(", ".join(missing))
                )
            for line_number, row in enumerate(reader, start=2):
                row_count += 1
                if row_count > MAX_TRANSLATION_ROWS:
                    raise NameTranslationCSVError("번역 CSV 행이 100,000개를 넘습니다.")
                values = {field: _clean(row.get(field)) for field in TRANSLATION_FIELDS}
                if any(len(value) > MAX_TEXT_LENGTH for value in values.values()):
                    raise NameTranslationCSVError("{}행에 너무 긴 값이 있습니다.".format(line_number))
                try:
                    schema_version = int(values["schema_version"])
                    parser_version = int(values["parser_version"])
                    unique_id = int(values["unique_id"])
                except ValueError as exc:
                    raise NameTranslationCSVError(
                        "{}행의 버전 또는 고유번호가 올바른 정수가 아닙니다.".format(line_number)
                    ) from exc
                if schema_version != NAME_TRANSLATION_CSV_SCHEMA_VERSION:
                    raise NameTranslationCSVError("지원하지 않는 번역 CSV 형식입니다.")
                if unique_id <= 0 or unique_id in seen_ids:
                    raise NameTranslationCSVError(
                        "{}행의 고유번호가 비어 있거나 중복되었습니다.".format(line_number)
                    )
                seen_ids.add(unique_id)
                source_hash = values["source_save_sha256"].lower()
                if len(source_hash) != 64 or any(ch not in "0123456789abcdef" for ch in source_hash):
                    raise NameTranslationCSVError("{}행의 원본 세이브 해시가 잘못되었습니다.".format(line_number))
                source_hashes.add(source_hash)
                parser_versions.add(parser_version)
                first_name = values["korean_first_name"]
                surname = values["korean_surname"]
                common_name = values["korean_common_name"]
                if not first_name and not surname and not common_name:
                    blank_count += 1
                    continue
                if not (
                    is_complete_korean_name(first_name)
                    and is_complete_korean_name(surname)
                    and is_complete_korean_name(common_name)
                ):
                    raise NameTranslationCSVError(
                        "{}행은 korean_first_name, korean_surname, "
                        "korean_common_name을 모두 완전한 한글로 입력해야 합니다.".format(
                            line_number,
                        )
                    )
                translations[unique_id] = ManualNameTranslation(
                    unique_id=unique_id,
                    original_name=values["original_name"],
                    original_first_name=values["original_first_name"],
                    original_surname=values["original_surname"],
                    original_common_name=values["original_common_name"],
                    nationality=values["nationality"],
                    korean_first_name=first_name,
                    korean_surname=surname,
                    korean_common_name=common_name,
                )
    except UnicodeError as exc:
        raise NameTranslationCSVError("번역 CSV는 UTF-8 인코딩이어야 합니다.") from exc

    if row_count == 0:
        raise NameTranslationCSVError("번역 CSV에 선수 행이 없습니다.")
    if len(source_hashes) != 1 or len(parser_versions) != 1:
        raise NameTranslationCSVError("번역 CSV의 원본 세이브 또는 파서 버전이 행마다 다릅니다.")
    if not translations:
        raise NameTranslationCSVError("입력된 한글 이름이 없습니다.")
    return ManualNameTranslationFile(
        source_save_sha256=next(iter(source_hashes)),
        parser_version=next(iter(parser_versions)),
        row_count=row_count,
        blank_translation_count=blank_count,
        translations=translations,
    )


def validate_manual_translations(
    translation_file: ManualNameTranslationFile,
    candidates: Sequence[GeneratedNameCandidate],
    *,
    source_save_sha256: str,
    parser_version: int,
) -> Tuple[ManualNameTranslation, ...]:
    if translation_file.source_save_sha256 != source_save_sha256:
        raise NameTranslationCSVError(
            "이 번역 CSV는 현재 선택한 원본 세이브에서 내보낸 파일이 아닙니다."
        )
    if translation_file.parser_version != parser_version:
        raise NameTranslationCSVError(
            "앱 파서 버전이 달라졌습니다. 원본 세이브에서 번역 CSV를 다시 내보내 주세요."
        )
    candidate_by_uid = {candidate.unique_id: candidate for candidate in candidates}
    validated: List[ManualNameTranslation] = []
    for unique_id, row in translation_file.translations.items():
        candidate = candidate_by_uid.get(unique_id)
        if candidate is None:
            raise NameTranslationCSVError(
                "고유번호 {}는 현재 세이브에서 안전하게 수정할 수 있는 선수가 아닙니다.".format(
                    unique_id
                )
            )
        expected = (
            _clean(candidate.original_name),
            _clean(candidate.first_name),
            _clean(candidate.surname),
            _clean(candidate.full_or_common_name),
            _clean(candidate.nationality),
        )
        actual = (
            row.original_name,
            row.original_first_name,
            row.original_surname,
            row.original_common_name,
            row.nationality,
        )
        if actual != expected:
            raise NameTranslationCSVError(
                "고유번호 {}의 원문 열이 바뀌었습니다. korean_ 열만 수정해 주세요.".format(unique_id)
            )
        validated.append(row)
    return tuple(validated)

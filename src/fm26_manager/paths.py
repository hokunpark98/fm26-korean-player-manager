from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path


APP_NAME = "FM26 Player Manager"
_PROJECT_FOLDER_MAX_CHARACTERS = 80
_PROJECT_FOLDER_MAX_BYTES = 240
_GENERATED_FOLDER_PREFIX = "_fm26_"


@dataclass(frozen=True)
class AppPaths:
    """macOS 관례에 맞는 앱 데이터 및 사용자 출력 경로."""

    data_dir: Path
    export_dir: Path

    @classmethod
    def default(cls) -> "AppPaths":
        data_override = os.environ.get("FM26_MANAGER_DATA_DIR")
        export_override = os.environ.get("FM26_MANAGER_EXPORT_DIR")

        data_dir = (
            Path(data_override).expanduser()
            if data_override
            else Path.home() / "Library" / "Application Support" / APP_NAME
        )
        export_dir = (
            Path(export_override).expanduser()
            if export_override
            else Path.home() / "Documents" / APP_NAME
        )
        return cls(data_dir=data_dir, export_dir=export_dir)

    @property
    def database_path(self) -> Path:
        return self.data_dir / "fm26_manager.sqlite3"

    def ensure(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.export_dir.mkdir(parents=True, exist_ok=True)


def safe_project_folder(name: str) -> str:
    source = " ".join(str(name).split()).strip()
    normalized = unicodedata.normalize("NFKC", source)
    normalized = "".join(
        "-" if unicodedata.category(character).startswith("C") else character
        for character in normalized
    )
    normalized = re.sub(r"[\\/:*?\"<>|]+", "-", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip(" .")

    def encoded_size(value: str) -> int:
        # macOS filesystems normalize names. Budget against decomposed UTF-8 so
        # an apparently short Hangul/emoji project name cannot exceed NAME_MAX.
        decomposed = unicodedata.normalize("NFD", value)
        return len(decomposed.encode("utf-8"))

    if (
        normalized
        and normalized == source
        and not normalized.casefold().startswith(_GENERATED_FOLDER_PREFIX)
        and len(normalized) <= _PROJECT_FOLDER_MAX_CHARACTERS
        and encoded_size(normalized) <= _PROJECT_FOLDER_MAX_BYTES
    ):
        return normalized
    digest = hashlib.sha256(source.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]
    prefix = "{}{}_".format(_GENERATED_FOLDER_PREFIX, digest)
    maximum_base_characters = _PROJECT_FOLDER_MAX_CHARACTERS - len(prefix)
    maximum_base_bytes = _PROJECT_FOLDER_MAX_BYTES - encoded_size(prefix)
    base_parts = []
    for character in normalized:
        if len(base_parts) >= maximum_base_characters:
            break
        candidate = "".join((*base_parts, character))
        if encoded_size(candidate) > maximum_base_bytes:
            break
        base_parts.append(character)
    base = "".join(base_parts).strip(" .") or "프로젝트"
    return "{}{}".format(prefix, base)

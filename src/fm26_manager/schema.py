from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


FM_SNAPSHOT_FIELDS = (
    "unique_id",
    "original_name",
    "nationality",
    "gender_code",
    "ethnicity_code",
    "is_generated",
)

CSV_HEADERS = {
    "unique_id": "고유번호",
    "original_name": "원어 이름",
    "korean_name": "한글 이름",
    "nationality": "국적",
    "gender_code": "성별 코드",
    "ethnicity_code": "인종 코드",
    "is_generated": "생성선수 여부",
    "face_image": "얼굴 이미지",
}


@dataclass
class StandardPlayer:
    unique_id: str
    original_name: str = ""
    nationality: str = ""
    gender_code: Optional[int] = None
    ethnicity_code: Optional[int] = None
    is_generated: Optional[bool] = None

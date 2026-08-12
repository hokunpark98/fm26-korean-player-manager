#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PROJECT_ROOT / "src"
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))

from fm26_manager.fm_save import FMSaveError, probe_fm_save  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="FM26 .fm 세이브의 컨테이너와 객체 디렉터리를 읽기 전용으로 분석합니다."
    )
    parser.add_argument("save", type=Path, help="분석할 .fm 세이브 경로")
    parser.add_argument(
        "--profiles-csv",
        type=Path,
        help="세이브의 인물 변경 레코드에서 복원한 이름·인종 코드를 CSV로 저장",
    )
    parser.add_argument(
        "--game-db-summary",
        action="store_true",
        help="game_db.dat의 PERSON_NAME 테이블과 인물 레코드 경계를 추가 분석",
    )
    args = parser.parse_args()
    try:
        result = probe_fm_save(args.save)
        print(result.to_json())
        if args.profiles_csv or args.game_db_summary:
            from fm26_manager.fm_save import FMSaveArchive

            archive = FMSaveArchive(args.save)
        if args.game_db_summary:
            print(archive.game_database_index().to_json())
        if args.profiles_csv:
            profiles = archive.changed_person_profiles()
            args.profiles_csv.parent.mkdir(parents=True, exist_ok=True)
            with args.profiles_csv.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(
                    [
                        "고유번호",
                        "표시 이름",
                        "이름",
                        "성",
                        "전체 이름",
                        "통용명",
                        "인종 코드",
                    ]
                )
                for profile in profiles:
                    writer.writerow(
                        [
                            profile.unique_id,
                            profile.display_name,
                            profile.first_name,
                            profile.surname,
                            profile.full_name,
                            profile.common_name,
                            "" if profile.ethnicity is None else profile.ethnicity,
                        ]
                    )
            print("변경 인물 CSV: {} ({}명)".format(args.profiles_csv, len(profiles)), file=sys.stderr)
    except FMSaveError as exc:
        print("분석 실패: {}".format(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""소스 체크아웃에서 바로 실행하기 위한 진입점."""

from pathlib import Path
import sys


sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from fm26_manager.__main__ import main


if __name__ == "__main__":
    raise SystemExit(main())


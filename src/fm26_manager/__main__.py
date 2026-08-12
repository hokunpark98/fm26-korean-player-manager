from __future__ import annotations

import sys

from . import __version__


def _run_packaged_self_test() -> int:
    """Load Qt and the scanner backend without starting the GUI.

    A frozen application must contain the native helper assembled by the
    PyInstaller build.  Source and wheel installs deliberately remain portable
    and may use the equivalent Python scanner when that helper is unavailable.
    """
    import struct

    from PySide6.QtCore import qVersion
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    from .name_csv import NAME_TRANSLATION_CSV_SCHEMA_VERSION
    from .uint32_scanner import UInt32IndexScanner

    if (
        not qVersion()
        or not issubclass(QApplication, QGuiApplication)
        or NAME_TRANSLATION_CSV_SCHEMA_VERSION != 2
    ):
        raise RuntimeError("bundled Qt self-test failed")
    is_frozen_application = bool(getattr(sys, "frozen", False))
    scanner = UInt32IndexScanner(
        4096,
        track_counts=True,
        backend="native" if is_frozen_application else "auto",
    )
    if is_frozen_application and scanner.backend_name != "native":
        raise RuntimeError("bundled native uint32 scanner is unavailable")
    scanner.scan_entry((b"prefix", struct.pack("<I", 2026), b"suffix"))
    if not scanner.is_reserved(2026) or scanner.occurrence_count(2026) != 1:
        raise RuntimeError("bundled uint32 scanner self-test failed")
    return 0


def main() -> int:
    if "--self-test" in sys.argv[1:]:
        return _run_packaged_self_test()
    try:
        from PySide6.QtCore import QCoreApplication
        from PySide6.QtWidgets import QApplication, QMessageBox
    except ImportError:
        print(
            "PySide6가 설치되지 않았습니다. 프로젝트 폴더에서 "
            "'python3 -m pip install -r requirements.txt'를 실행해 주세요.",
            file=sys.stderr,
        )
        return 1

    from .paths import APP_NAME, AppPaths
    from .service import PlayerImportService
    from .storage import Database
    from .ui import MainWindow

    QCoreApplication.setOrganizationName("FM26Tools")
    QCoreApplication.setOrganizationDomain("local.fm26tools")
    QCoreApplication.setApplicationName(APP_NAME)
    QCoreApplication.setApplicationVersion(__version__)

    app = QApplication(sys.argv)
    app.setApplicationDisplayName("FM26 생성선수 관리자")

    try:
        paths = AppPaths.default()
        paths.ensure()
        database = Database(paths.database_path)
        database.initialize()
        service = PlayerImportService(database, paths.export_dir)
        window = MainWindow(database, service, paths)
        window.show()
    except Exception as exc:
        QMessageBox.critical(None, "앱 시작 실패", "초기화할 수 없습니다:\n{}".format(exc))
        return 1

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
